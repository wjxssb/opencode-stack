#!/usr/bin/env python3
"""A window for the tests that says what reaches it: one line of JSON per event in LOG, and it changes its colour with
every press. A right press opens a menu over it (a window its program manages itself, as toolkits do), a middle press a
dialog that is transient for it.

  testkit_window.py TITLE RRGGBB LOG [WIDTHxHEIGHT] [--tick] [--class=NAME] [--startup=ID] [--role=ROLE] [--close-on-press]
                    [--transient-for=WINDOW]

--second=TITLE: the same process also has a window of its own beside it (a second document), where="second" in LOG.
--menu-grab: the menu is one window made at the start and shown again each time (as GTK and Qt keep a menu's window),
             it takes the keyboard while it is open (as their menus do), and Escape or a press in it closes it; u in it
             gives it the focus, lets go of the keyboard and gives the focus back to the window, the menu staying open.
--splash: a splash window (_NET_WM_WINDOW_TYPE_SPLASH) is shown for a moment before the window, then goes.
--hidden: its window is made but not shown (a program that runs only in the tray, without an icon that answers).
--tray[=PATH]: the same, with an icon in the tray (org.kde.StatusNotifierItem at PATH, /org/ayatana/NotificationItem/testkit
           when none is named, on the session bus): Activate on it shows the window (what="activated" in LOG).
--paste: Ctrl+V (and Ctrl+Shift+V) reads the clipboard as a toolkit does (TARGETS, then UTF8_STRING, in pieces when it is
         long), Shift+Insert reads PRIMARY (as xterm does): what="pasted" in LOG with the text, the selection, whether Shift
         was down and what it was offered. --paste-delay=SECONDS: it asks that long after the key (a busy program).
--pty=COMMAND: COMMAND runs on a terminal of its own under this process (a terminal program's shell), as its session's
         leader; what it writes is read and dropped.
--focus-reset: a text focus of its own, as WeChat's: a press of button 1 in the window puts it on what is there ("bubble",
         what a drag selects), and the window coming to the front again (FocusIn from elsewhere) puts it back on the empty
         message box ("box"), what="focus_reset" in LOG. Every key in LOG says where it went (text_focus); Ctrl+C there is
         what="copied" with it.
--no-pid: its windows do not name its process (_NET_WM_PID).
--steady: a press does not change its colour (what a still of it shows stays so while a button is down).
--ask-first: asked to close, it keeps its window (a program that asks about unsaved work first). --linger: asked to close,
its window goes and the program runs on.
--single: a program that keeps one copy (WeChat, an Electron app): started again while a window of the same title is there,
it brings that one to the front and ends. --class: what it says it is (WM_CLASS), --startup: what it was started for (_NET_STARTUP_ID), --close-on-press: it is gone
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
    if "--single" in sys.argv:
        listed = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
        for wid in (listed.value if listed else []):
            name = d.create_resource_object("window", wid).get_full_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"))
            if name and bytes(name.value) == title.encode():
                from Xlib import protocol
                root.send_event(protocol.event.ClientMessage(window=d.create_resource_object("window", wid),
                                                             client_type=d.intern_atom("_NET_ACTIVE_WINDOW"), data=(32, [2, X.CurrentTime, 0, 0, 0])),
                                event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
                d.sync()
                log.write(json.dumps({"t": time.time(), "what": "handed", "to": int(wid), "cwd": os.getcwd()}) + "\n")
                return
    masks = (X.ButtonPressMask | X.ButtonReleaseMask | X.PointerMotionMask | X.KeyPressMask | X.KeyReleaseMask |
             X.StructureNotifyMask | X.ExposureMask | X.FocusChangeMask | (X.PropertyChangeMask if "--paste" in sys.argv else 0))
    shell_fd = None
    if option("pty"):
        import pty
        import shlex
        child, shell_fd = pty.fork()
        if child == 0:
            os.execvp(shlex.split(option("pty"))[0], shlex.split(option("pty")))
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
    if "--no-pid" not in sys.argv:          # --no-pid: a toolkit that does not say its process (_NET_WM_PID)
        w.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
    w.set_wm_protocols([d.intern_atom("WM_DELETE_WINDOW")])
    if "--splash" in sys.argv:
        splash = root.create_window(200, 200, 300, 200, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent, background_pixel=0xFFFFFF)
        splash.set_wm_class((option("class") or "testkit").lower(), option("class") or "Testkit")
        splash.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        splash.change_property(d.intern_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32, [d.intern_atom("_NET_WM_WINDOW_TYPE_SPLASH")])
        splash.map()
        d.sync()
        log.write(json.dumps({"t": time.time(), "what": "splash", "wid": splash.id}) + "\n")
        time.sleep(1.0)
        splash.destroy()
        d.sync()
    asked_r = None
    if option("tray") is not None or "--tray" in sys.argv:
        asked_r = tray(option("tray") or "/org/ayatana/NotificationItem/testkit", log)
    if asked_r is None and "--hidden" not in sys.argv:
        w.map()
    d.flush()
    others, shown, n, ticked, stale = {}, colour, 0, 0.0, False
    focus_reset, text_focus = "--focus-reset" in sys.argv, "box"
    clipboard, pasted_into = d.intern_atom("CLIPBOARD"), d.intern_atom("_TESTKIT_PASTED")
    targets_atom, utf8, incr = d.intern_atom("TARGETS"), d.intern_atom("UTF8_STRING"), d.intern_atom("INCR")
    pasting = {}
    low, high = d.display.info.min_keycode, d.display.info.max_keycode

    def say(**record):
        log.write(json.dumps({"t": time.time(), **record}, ensure_ascii=False) + "\n")

    def paint(window, pixel):
        window.change_attributes(background_pixel=pixel)
        window.clear_area(0, 0, 0, 0)
        d.flush()

    def another(kind, x, y):
        reused = next((o for o, k in others.values() if k == "menu"), None) if kind == "menu" and "--menu-grab" in sys.argv else None
        if reused is not None:
            reused.configure(x=x, y=y)
            reused.map()
            d.flush()
            grab_menu(reused)
            return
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
        if kind == "menu" and "--menu-grab" in sys.argv:
            grab_menu(o)

    def grab_menu(o):
        for _ in range(50):
            if o.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime) == X.GrabSuccess:
                say(what="menu_grab", wid=o.id)
                return
            time.sleep(0.02)

    def close_menu(wid):
        if "--menu-grab" in sys.argv:
            others[wid][0].unmap()          # kept for the next time (the grab ends with it)
        else:
            others.pop(wid)[0].destroy()
        d.flush()

    if "--menu-grab" in sys.argv:              # made now, shown at the first right press
        o = root.create_window(0, 0, 160, 120, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent,
                               background_pixel=0x22AA22, event_mask=X.ButtonPressMask | X.KeyPressMask, override_redirect=1)
        others[o.id] = (o, "menu")
        d.flush()
        say(what="menu_made", wid=o.id)
    if option("second"):
        o = root.create_window(80, 80, 500, 360, 0, d.screen().root_depth, X.InputOutput, X.CopyFromParent, background_pixel=0x885500,
                               event_mask=X.ButtonPressMask | X.KeyPressMask | X.KeyReleaseMask)
        o.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, option("second").encode())
        o.set_wm_name(option("second").encode("ascii", "replace").decode())
        if "--no-pid" not in sys.argv:
            o.change_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        o.map()
        d.flush()
        others[o.id] = (o, "second")
        say(what="second", wid=o.id)
    def read_pasted():
        """The text the clipboard's owner put on the window, also in pieces (INCR)."""
        got = w.get_full_property(pasted_into, X.AnyPropertyType)
        if got is None:
            return None, None
        if got.property_type != incr:
            w.delete_property(pasted_into)
            return bytes(got.value), d.get_atom_name(got.property_type)
        pieces, kind = [], None
        w.delete_property(pasted_into)
        d.flush()
        deadline = time.time() + 10
        while time.time() < deadline:
            e = d.next_event()
            if e.type == X.PropertyNotify and e.window.id == w.id and e.atom == pasted_into and e.state == X.PropertyNewValue:
                piece = w.get_full_property(pasted_into, X.AnyPropertyType)
                w.delete_property(pasted_into)
                d.flush()
                if piece is None or not len(piece.value):
                    return b"".join(pieces), kind
                kind = d.get_atom_name(piece.property_type)
                pieces.append(bytes(piece.value))
        return None, "INCR never ended"

    say(what="start", wid=w.id)
    while True:
        if not d.pending_events():
            ready = select.select([d.fileno(), *([asked_r] if asked_r is not None else []),
                                   *([shell_fd] if shell_fd is not None else [])], [], [], 0.05)[0]
            if shell_fd is not None and shell_fd in ready:
                try:
                    os.read(shell_fd, 65536)
                except OSError:
                    os.close(shell_fd)
                    shell_fd = None
            if asked_r is not None and asked_r in ready:
                os.read(asked_r, 64)
                w.map()
                d.flush()
                say(what="activated", wid=w.id)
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
            if focus_reset and where == "window" and e.detail == 1:
                text_focus = "bubble"
            if "--close-on-press" in sys.argv:
                w.destroy()
                d.sync()
                return
            if where == "menu":
                close_menu(e.window.id)
            elif where == "window" and e.detail in (1, 3, 2):
                if "--steady" not in sys.argv:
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
            say(what="key" if e.type == X.KeyPress else "keyup", where=where, char=char, state=e.state,
                **({"text_focus": text_focus} if focus_reset else {}))
            if focus_reset and e.type == X.KeyPress and e.state & X.ControlMask and sym in (XK.XK_c, XK.XK_C):
                say(what="copied", text_focus=text_focus)
            ctrl_v = e.state & X.ControlMask and sym in (XK.XK_v, XK.XK_V)
            shift_insert = e.state & X.ShiftMask and sym == XK.XK_Insert
            if "--paste" in sys.argv and e.type == X.KeyPress and (ctrl_v or shift_insert):
                selection = clipboard if ctrl_v else Xatom.PRIMARY
                pasting.update(shift=bool(e.state & X.ShiftMask), time=e.time, selection=selection)
                if option("paste-delay"):
                    time.sleep(float(option("paste-delay")))
                w.convert_selection(selection, targets_atom, pasted_into, e.time)
                d.flush()
            if where == "menu" and e.type == X.KeyPress and sym == XK.XK_Escape:
                close_menu(e.window.id)
            elif where == "menu" and e.type == X.KeyPress and sym == XK.XK_u and "--menu-grab" in sys.argv:
                # u: the menu takes the focus, lets go of the keyboard and stays open; then the focus goes back to the
                # window (a toolkit that ends its grab this way: no focus event marks the grab's end)
                menu = others[e.window.id][0]
                menu.set_input_focus(X.RevertToParent, X.CurrentTime)
                d.ungrab_keyboard(X.CurrentTime)
                d.sync()
                w.set_input_focus(X.RevertToParent, X.CurrentTime)
                d.sync()
                say(what="menu_let_go", wid=menu.id)
        elif e.type == X.SelectionNotify and pasting:
            if e.target == targets_atom:
                got = w.get_full_property(pasted_into, X.AnyPropertyType) if e.property else None
                offered = [d.get_atom_name(a) for a in got.value] if got is not None else []
                pasting["offered"] = offered
                w.delete_property(pasted_into)
                w.convert_selection(pasting["selection"], utf8, pasted_into, pasting["time"])
                d.flush()
            else:
                data, kind = read_pasted() if e.property else (None, None)
                say(what="pasted", text=None if data is None else data.decode("utf-8", "replace"), shift=pasting["shift"],
                    offered=pasting.get("offered"), type=kind, selection=d.get_atom_name(pasting["selection"]))
                pasting.clear()
        elif e.type == X.MappingNotify:
            stale = True
        elif e.type == X.ConfigureNotify and e.window.id == w.id:
            say(what="size", width=e.width, height=e.height)
        elif e.type == X.ClientMessage:
            say(what="close")
            if "--ask-first" in sys.argv:       # a program that asks something before it closes: its window stays
                continue
            if "--linger" in sys.argv:          # its window goes, the program goes on (an emulator saving, a server)
                w.destroy()
                d.sync()
                while True:
                    time.sleep(60)
            return
        elif e.type in (X.FocusIn, X.FocusOut):
            say(what="focus" if e.type == X.FocusIn else "blur", **({"mode": e.mode, "detail": e.detail} if focus_reset else {}))
            # Brought to the front again from elsewhere: WeChat puts its keyboard focus on the empty message box (measured by
            # the OpenCode Watch, 2026-11-29). Not a focus change inside the window, nor one a grab makes.
            if focus_reset and e.type == X.FocusIn and e.window.id == w.id and e.mode == X.NotifyNormal and \
                    e.detail in (X.NotifyAncestor, X.NotifyVirtual, X.NotifyNonlinear, X.NotifyNonlinearVirtual):
                text_focus = "box"
                say(what="focus_reset")


def tray(path, log):
    """An icon in the tray: org.kde.StatusNotifierItem at path on the session bus, answered by a thread of its own. Returns
    the end of a pipe that is written to when the icon is activated (clicked)."""
    import threading
    from gi.repository import Gio, GLib
    asked_r, asked_w = os.pipe()
    info = Gio.DBusNodeInfo.new_for_xml(
        "<node><interface name='org.kde.StatusNotifierItem'><method name='Activate'><arg type='i' direction='in'/>"
        "<arg type='i' direction='in'/></method><property name='Id' type='s' access='read'/></interface></node>").interfaces[0]
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def method(connection, sender, object_path, interface, name, parameters, invocation):
        os.write(asked_w, b"x")
        invocation.return_value(None)

    bus.register_object(path, info, method, lambda *_: GLib.Variant("s", "testkit"), None)
    tray.kept = bus                     # (the bus's connection closes with its last reference: the icon with it)
    threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
    log.write(json.dumps({"t": time.time(), "what": "tray", "bus": bus.get_unique_name(), "path": path}) + "\n")
    return asked_r


if __name__ == "__main__":
    main()
