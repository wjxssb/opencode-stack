#!/usr/bin/env python3
"""A program's icon in the desktop's tray, and a desktop window the program put away there.

A program that "closes to the tray" (WeChat, a chat program, a music player) withdraws its window: it is not minimized, it
is no longer on the desktop at all, and the window manager cannot bring it to the front. Only the program shows it again,
when its icon is clicked (StatusNotifierItem.Activate). A card that mirrors such a window (mirror_host.py) kept showing
its last picture, a selection in it too, while every click and key the user sent was dropped (2026-11-29, the user on the
OpenCode Watch: select, 复制, "没有复制到" again and again; the window was in the tray).

  window_state(d, wid)                     "shown" | "minimized" | "withdrawn" | "elsewhere" | "gone"
  show_hidden(state, pid, address, key)    asks the program's icon to show its withdrawn window, at most once at a time
  tray_item(desktop, pids)                 the icon of one of these processes on the desktop's message bus (card_open.py)

Activate is asked only while the window is withdrawn, under a lock of the window's own (mirror_host.py and the feed both
ask): for some programs a second Activate puts the window away again.
"""
import fcntl
import os
import re
import time
from pathlib import Path

SNI = "org.kde.StatusNotifierItem"
TRAY_NODES, TRAY_TIME = 64, 3.0          # objects looked at in one program at most, and seconds for all of it
SHOW_WAIT = 2.0                          # how long the program may take to show its window after its icon is asked
LOCK_WAIT = TRAY_TIME + SHOW_WAIT + 3.0  # how long one asker waits for another's turn


class TrayItem:
    """A program's icon in the tray (StatusNotifierItem) on the desktop's message bus: activate() is what a click on the
    icon does (the program shows its window)."""

    def __init__(self, address, name, path, pid):
        self.address, self.name, self.path, self.pid = address, name, path, pid

    def activate(self):
        from gi.repository import Gio, GLib
        bus = bus_at(self.address)
        try:
            bus.call_sync(self.name, self.path, SNI, "Activate", GLib.Variant("(ii)", (0, 0)), None, Gio.DBusCallFlags.NONE, 2000, None)
        finally:
            bus.close_sync(None)


def bus_at(address):
    from gi.repository import Gio
    return Gio.DBusConnection.new_for_address_sync(
        address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)


def tray_item(desktop, pids):
    """The tray icon of one of these processes on the desktop's message bus, or None. Asks the bus who each connection is
    and then only the program's own connections what they hold: never the tray's host (GNOME Shell; a crash there logs
    the user out) and nothing on the accessibility bus."""
    address, pids = desktop.get("DBUS_SESSION_BUS_ADDRESS"), set(pids or ())
    if not address or not pids:
        return None
    try:
        from gi.repository import Gio, GLib
        import xml.etree.ElementTree as ElementTree
        bus = bus_at(address)
    except Exception:  # noqa: BLE001 - no bus, or no GLib: nothing is known of a tray
        return None
    deadline = time.monotonic() + TRAY_TIME

    def call(name, path, interface, method, args, answer):
        return bus.call_sync(name, path, interface, method, args, GLib.VariantType(answer), Gio.DBusCallFlags.NONE, 1000, None).unpack()
    try:
        names = call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ListNames", None, "(as)")[0]
        for name in names:
            if not name.startswith(":") or time.monotonic() > deadline:
                continue
            try:
                pid = call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                           GLib.Variant("(s)", (name,)), "(u)")[0]
            except GLib.Error:
                continue
            if pid not in pids:
                continue
            # Where its icon is: /StatusNotifierItem (Qt, KDE, Chromium), else found by asking the program what it holds.
            queue, seen = ["/StatusNotifierItem", "/"], set()
            while queue and len(seen) < TRAY_NODES and time.monotonic() < deadline:
                path = queue.pop(0)
                if path in seen:
                    continue
                seen.add(path)
                try:
                    told = call(name, path, "org.freedesktop.DBus.Introspectable", "Introspect", None, "(s)")[0]
                    node = ElementTree.fromstring(told)
                except (GLib.Error, ElementTree.ParseError):
                    continue
                if any(i.get("name") == SNI for i in node.findall("interface")):
                    return TrayItem(address, name, path, pid)
                queue += [(path.rstrip("/") + "/" + c.get("name")) for c in node.findall("node") if c.get("name")]
        return None
    except GLib.Error:
        return None
    finally:
        bus.close_sync(None)


# ---- a window put away in the tray -------------------------------------------------------------------------------------
def window_state(d, wid):
    """What became of a desktop window, as the X server and the window manager's WM_STATE say:
    "shown"      on the screen (whatever covers it);
    "elsewhere"  mapped but not viewable (another workspace: the window manager hid its frame);
    "minimized"  unmapped with WM_STATE Iconic: the window manager brings it back when asked (_NET_ACTIVE_WINDOW);
    "withdrawn"  unmapped with WM_STATE Withdrawn or none: the program put it away (the tray); only it shows it again;
    "gone"       destroyed."""
    from Xlib import X
    try:
        window = d.create_resource_object("window", wid)
        attributes = window.get_attributes()
        if attributes.map_state == X.IsViewable:
            return "shown"
        if attributes.map_state == X.IsUnviewable:
            return "elsewhere"
        atom = d.intern_atom("WM_STATE")
        value = window.get_full_property(atom, atom)
        state = int(value.value[0]) if value and len(value.value) else 0
    except Exception:  # noqa: BLE001 - BadWindow: it closed
        return "gone"
    return {1: "shown", 3: "minimized"}.get(state, "withdrawn")


def pid_of(d, wid):
    """The process that made a window, as the X server knows its client (XRes); else what the window says."""
    from Xlib import X
    try:
        from Xlib.ext import res
        ids = d.res_query_client_ids([{"client": wid, "mask": res.LocalClientPIDMask}]).ids
        if ids and ids[0].value:
            return int(ids[0].value[0])
    except Exception:  # noqa: BLE001 - no XRes on this server, or the window is gone
        pass
    try:
        value = d.create_resource_object("window", wid).get_full_property(d.intern_atom("_NET_WM_PID"), X.AnyPropertyType)
        return int(value.value[0]) if value and len(value.value) else None
    except Exception:  # noqa: BLE001
        return None


def lock_path(key):
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "opencode-agent-screens"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base / f"tray-{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.lock"


def show_hidden(state, pid, address, key, wait=SHOW_WAIT):
    """Asks the program's tray icon to show its withdrawn window, as a click on the icon does, and waits for it.
    `state()` reads the window's state now (window_state); `key` names the window (its display and id) for the lock that
    keeps two askers from asking twice. What came of it:
    "shown"        it was shown already when this one's turn came (another asker, or the user, showed it): nothing asked;
    "shown_now"    asked, and it is on the screen now (or minimized or on another workspace: no longer the program's to show);
    "no_icon"      no icon of its process answers on the bus;
    "no_answer"    its icon did not take the click;
    "not_shown"    asked, and the window is still away after `wait`;
    "gone"         the window closed;
    "busy"         another asker kept the lock too long."""
    try:
        handle = open(lock_path(key), "a")
    except OSError:
        return "busy"
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return "busy"
                time.sleep(0.05)
        now = state()
        if now == "gone":
            return "gone"
        if now != "withdrawn":
            return "shown"
        item = tray_item({"DBUS_SESSION_BUS_ADDRESS": address}, [pid] if pid else [])
        if item is None:
            return "no_icon"
        # Looking the icon up takes up to TRAY_TIME: the user may have clicked the icon meanwhile (the lock does not hold a
        # real click back), and a second Activate would put the window away again (Codex on pull request 64).
        now = state()
        if now == "gone":
            return "gone"
        if now != "withdrawn":
            return "shown"
        try:
            item.activate()
        except Exception:  # noqa: BLE001 - its icon did not answer
            return "no_answer"
        end = time.monotonic() + wait
        while time.monotonic() < end:
            now = state()
            if now == "gone":
                return "gone"
            if now != "withdrawn":
                return "shown_now"
            time.sleep(0.05)
        return "not_shown"
    finally:
        handle.close()
