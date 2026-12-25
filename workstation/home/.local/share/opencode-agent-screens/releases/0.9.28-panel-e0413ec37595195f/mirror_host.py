#!/usr/bin/env python3
"""A program the user already has open on their desktop, shown in OpenCode's side panel as it is (2026-11-28, the user:
「如果只能开一个…就只开一个，就直接把已经打开的…在 OpenCode 侧栏操作，就相当于直接在已经打开的上面操作，而不是再单开一个」).

A program that keeps one copy (WeChat, Claude, an Electron app, LibreOffice) cannot be opened a second time on a screen of
its own: it would hand its window to the copy that runs, or start blank with a profile nobody signed in to. Its one window
stays where it is. This host is a window of the agent screen, as a card's screen is, that shows that window's own pixels
(whole also while something covers it: the desktop's compositor keeps them) and passes what reaches it on: a click or a
scroll becomes the same on the desktop window, keys are typed into it. While that happens the window is brought to the front
on the desktop and the pointer moves there; a moment after the last of it the pointer is put back. The window stays in front
while the user works in the card: brought to the front again, a program such as WeChat moves its keyboard focus to its
empty message box, and a copy after a select reached nothing (the OpenCode Watch, 2026-11-29). The window that was in front
before comes back only when the user is done: after IDLE with no input, when the card loses the keyboard or the stage, or
when it closes. Pointer movement alone is not passed on: it would pull the user's pointer away from where they are.

A program that closes to the tray (WeChat) withdraws its window: the window manager cannot bring it to the front, and the
card would go on showing its last picture while every input is dropped (2026-11-29: select, 复制, "没有复制到" on the
OpenCode Watch). While the window is away the card shows that picture dimmed; input then is not passed on (it was aimed at
a picture that is not there) and the program's tray icon is asked to show the window (desktop_tray.show_hidden), as a
click on the icon would. Once it is back, the card shows it as it is and the next input goes in.

Closing the card ends only this host: the program stays open on the desktop. The host ends when its window goes.

  mirror_host.py --dir DIR --title T --host-display :418 --host-xauthority FILE --source-display :1
                 [--source-xauthority FILE] --window WID --width W --height H

DIR/host.json {"pid", "start", "windows", "mirror": {"display", "window"}} is written for card_open.py; DIR/app-exit.json
when it ended; DIR/input.json {"ts"} at most once a second while input comes (mirror_relaunch.py waits for quiet).

A new release takes over a running mirror without losing it (mirror_relaunch.py, at a go-live): started with
--replaces PID:START:WINDOW it makes its card window where that host's is, just below it, tagged _OPENCODE_REPLACES (the
tiler and the feed do not show it while the other is there: agent_screens.cards_of), then asks that host to go: SIGUSR1
(--handover; it leaves the program in front and writes DIR/handover.json with what it held) or SIGTERM (a release that
cannot hand over). Once it has gone, this one is the card.
"""
import argparse
import errno
import fcntl
import json
import os
import re
import select
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import card_view  # noqa: E402
from agent_screens import shrunk  # noqa: E402
import card_watch  # noqa: E402
import desktop_tray  # noqa: E402
import stage  # noqa: E402

FRAME = 1 / 15                  # pictures a second at most
LOOK = 1.0                      # looked at this often also when the desktop says nothing changed
WATCH_ASK = 0.25                # how often a card nobody watches asks whether someone does now (a stat)
LOOK_OPEN = 0.25                # ...and this often while a dialog or menu of the program is open (it is read, not watched)
SETTLE = 0.9                    # after the last input this long, the pointer (and Caps Lock) is put back as the user had it
# ...and after this long with no input in the card, the window that was in front before. Long enough for what the user does
# between two inputs in one go (a select, the key pad opened, 复制 found: seconds; reading a message and choosing what to
# answer), short enough that a card left alone does not keep the program over the user's own window for long. Leaving the
# card (keyboard, stage) or closing it puts it back at once, so this only counts when the user simply stops.
IDLE = float(os.environ.get("OPENCODE_MIRROR_IDLE") or 0) or 20.0
LEAVE_GRACE = 1.0               # the card without the keyboard this long is left: an agent's keys elsewhere take it for a moment
STAGE_LOOK = 0.25               # how often the stage is read while the program is kept in front
INPUT_TOLD = 1.0                # DIR/input.json written at most this often
TAKEOVER_WAIT = float(os.environ.get("OPENCODE_MIRROR_TAKEOVER_WAIT") or 0) or 15.0   # after this long without the host taken over
                                # from going, it is said (and waited for on)
REPLACES_KEEP = 5.0             # _OPENCODE_REPLACES stays this long after: the tiler sees the change on its next pass
ACTIVATE_WAIT = 0.35            # how long the window may take to come to the front
LEND_MOST = int(os.environ.get("OPENCODE_MIRROR_LEND_MOST") or 0) or None   # keys lent at once at most (tests make it small)
HIDDEN_DIM = 0.45               # the last picture of a window put away in the tray, this bright: what is seen is not there now
HIDDEN_AGAIN = 5.0              # input while the window is away asks its tray icon at most this often
HELD_MOST = 30.0                # a key or button held this long with no input at all is let go of (audit)
NO_KEY_WAIT = 0.25              # no key free to lend: looked at again this much later, not at once (audit)
# Keys that reach the desktop itself, not the program: never passed on (audit: Super opens the activities, Alt+F2 a
# command line, Alt+Tab another window, Ctrl+Alt+... the system).
DESKTOP_KEYS = {"Super_L", "Super_R", "Hyper_L", "Hyper_R", "Meta_L", "Meta_R", "Print", "Sys_Req", "Multi_key"}
LEND_HOLD = 1.5                 # a key lent for a character keeps it this long after it is let go of: a slow program reads the
                                # map when it handles the key, not when it was sent (card_input.Hands does the same)
BACKDROP = 0x141821             # beside a picture that does not fill the card (agent_screens.BACKDROP)
PUT_BYTES = 192 << 10           # bytes of one put_image request
ALL = (0, 0, 1 << 15, 1 << 15)  # a box no window is larger than: all of it (as card_view.Watch says it)
REACH = 4                       # pixels of the card around a changed box that change with it: LANCZOS reaches 3, and the
                                # averaged block before it less than one more
MODIFIERS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Super_L", "Super_R", "Meta_L", "Meta_R",
             "ISO_Level3_Shift", "Mode_switch", "Hyper_L", "Hyper_R"}


def write_json(path, record):
    tmp = Path(path).with_name(f"{Path(path).name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False))
    os.replace(tmp, path)


def connect(name, auth):
    from Xlib import display
    if auth:
        os.environ["XAUTHORITY"] = auth
    else:
        os.environ.pop("XAUTHORITY", None)
    return display.Display(name)


_NAMES = {}


def keysym_name(symbol):
    """A keysym's name ("Shift_L", "Super_L", "a"): XK.keysym_to_string gives the character a key types, None for
    the keys that type none, so a check by name never matched them (found in the audit)."""
    if not _NAMES:
        from Xlib import XK
        for attr in dir(XK):
            if attr.startswith("XK_"):
                _NAMES.setdefault(getattr(XK, attr), attr[3:])
    return _NAMES.get(symbol)


class Book:
    """Which spare keys of a desktop's keyboard are lent, and by whom: one book for every mirror on that desktop, read and
    changed under a lock (two cards typing at once never take the same key, nor give back each other's; Codex on PR 58)."""

    def __init__(self, display_name):
        base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "opencode-agent-screens"
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", display_name)
        self.lock, self.path = base / f"lent-{name}.lock", base / f"lent-{name}.json"
        self.depth = 0

    # Taken again inside itself (flush holds it around the whole of its input, lend and forget take it too): one lock,
    # one order. The book is always taken before the desktop's X server is grabbed, never while it is grabbed; a host
    # that grabbed the server and then waited for the book deadlocked with one that held the book and waited on the
    # server (Codex on pull request 58).
    def __enter__(self):
        self.depth += 1
        if self.depth > 1:
            return self
        self.fd = os.open(self.lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            self.rows = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.rows = {}
        return self

    def __exit__(self, *_):
        self.depth -= 1
        if self.depth:
            return
        try:
            write_json(self.path, self.rows)
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)

    def mine(self, code):
        return self.rows.get(str(code), {}).get("pid") == os.getpid()

    def strays(self):
        """Keys lent by a mirror that has ended without giving them back: (code, symbol)."""
        gone = []
        for code, row in list(self.rows.items()):
            pid = row.get("pid")
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, 0)
            except (OSError, TypeError):
                gone.append((int(code), row.get("symbol")))
                del self.rows[code]
        return gone


def fit(source, room):
    """Where the source's picture goes in the card: (scale, x, y, width, height). Smaller when it does not fit, never larger
    (a larger copy is a blurred one)."""
    scale = min(1.0, room[0] / max(1, source[0]), room[1] / max(1, source[1]))
    w, h = max(1, round(source[0] * scale)), max(1, round(source[1] * scale))
    return scale, (room[0] - w) // 2, (room[1] - h) // 2, w, h


def place(size, box, room):
    """Where the canvas goes in the card: (scale, x, y, width, height). The canvas is BOX (x, y, width, height in the
    window's own coordinates): the window and the program's dialogs and menus that reach beyond it (Codex on pull request
    59: they were cut off at the window's edges). The window keeps the place it has alone while the card has room for the
    rest beside it, and moves only as far as it must; what does not fit at all is made smaller as a whole."""
    scale, ox, oy, _, _ = fit(size, room)
    bx, by, bw, bh = box
    if scale == 1.0 and bw <= room[0] and bh <= room[1]:
        x = min(max(ox, -bx), room[0] - (bx + bw)) + bx
        y = min(max(oy, -by), room[1] - (by + bh)) + by
        return 1.0, x, y, bw, bh
    return fit((bw, bh), room)


def meet(a, b):
    """Whether two boxes (x, y, width, height) have a pixel in common."""
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def joined(a, b):
    """The box round two boxes (x, y, width, height); either may be None (nothing)."""
    if a is None or b is None:
        return a or b
    x, y = min(a[0], b[0]), min(a[1], b[1])
    return x, y, max(a[0] + a[2], b[0] + b[2]) - x, max(a[1] + a[3], b[1] + b[3]) - y


def canvas_point(view, box, x, y):
    """A place in the card as a place in the window's coordinates (kept on the canvas)."""
    scale, ox, oy, _, _ = view
    bx, by, bw, bh = box
    return (min(bx + bw - 1, max(bx, bx + round((x - ox) / scale))),
            min(by + bh - 1, max(by, by + round((y - oy) / scale))))


def case_of(symbol):
    """A keysym's small and capital letter (libX11's XConvertCase; the same symbol twice for what is no letter)."""
    global _CONVERT
    if _CONVERT is None:
        try:
            import ctypes
            x11 = ctypes.CDLL("libX11.so.6")
            x11.XConvertCase.argtypes = [ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong)]
            x11.XConvertCase.restype = None

            def convert(sym):
                lower, upper = ctypes.c_ulong(), ctypes.c_ulong()
                x11.XConvertCase(sym, ctypes.byref(lower), ctypes.byref(upper))
                return lower.value, upper.value
            _CONVERT = convert
        except (OSError, AttributeError):
            def convert(sym):                       # Latin-1 and Unicode keysyms only
                if sym < 0x100 or sym & 0xFF000000 == 0x01000000:
                    char, unicode = chr(sym & 0xFFFFFF), sym >= 0x100
                    lo, up = char.lower(), char.upper()
                    if len(lo) == 1 and len(up) == 1 and (unicode or (ord(lo) < 0x100 and ord(up) < 0x100)):
                        wrap = (lambda c: ord(c) | 0x01000000) if unicode else ord
                        return wrap(lo), wrap(up)
                return sym, sym
            _CONVERT = convert
    return _CONVERT(symbol)


_CONVERT = None


def chosen(plain, shifted, state):
    """The keysym a key of the agent screen types with STATE: Shift picks its second level, and Caps Lock turns a letter's
    case as Shift does (with both, a small letter: XKB's ALPHABETIC). Caps Lock of the agent screen was not read (Codex on
    pull request 59), while caps_off() turns the desktop's off for typing: letters came out in the wrong case."""
    from Xlib import X
    lower, upper = case_of(plain)
    if not shifted:
        shifted = upper if upper != lower else plain        # a key with one level: its capital (the core protocol's rule)
    letter = lower != upper and plain == lower and shifted == upper
    shift = bool(state & X.ShiftMask)
    if letter and state & X.LockMask:
        shift = not shift
    return (shifted if shift else plain) or plain


class Mirror:
    def __init__(self, a):
        from Xlib import X, Xatom
        from Xlib.ext import damage
        self.a, self.dir = a, Path(a.dir)
        self.src = connect(a.source_display, a.source_xauthority)
        self.dst = connect(a.host_display, a.host_xauthority)
        self.atom = lambda d, name: d.intern_atom(name)
        self.root = self.src.screen().root
        self.target = self.src.create_resource_object("window", a.window)
        # (FocusChange: a focus event in normal mode on it says no grab stands; read_desktop)
        self.target.change_attributes(event_mask=X.StructureNotifyMask | X.PropertyChangeMask | X.FocusChangeMask)
        # Its pixels kept whole while other windows cover it: a compositing desktop keeps them for its frame already, and
        # a window of its own is asked for this one window only (automatic: nothing about how it is shown changes).
        self.redirected = False
        if self.src.has_extension("Composite"):
            from Xlib.ext import composite
            try:
                self.target.composite_redirect_window(composite.RedirectAutomatic)
                self.src.sync()
                self.redirected = True
            except Exception:  # noqa: BLE001 - asked already by someone: it is kept anyway
                pass
        # What of the window changed, said by the desktop as a box. The protocol wants its version asked for before
        # anything else (2026-12-22: without that the request was refused, "major_opcode = 143, minor_opcode = 1" in
        # host.log, no notice ever came, and the card showed the window as it was at the last look: one picture a second).
        self.damage = None
        if self.src.has_extension("DAMAGE"):
            self.src.damage_query_version()
            self.damage = self.target.damage_create(damage.DamageReportBoundingBox)
        # hurt: the box of the window said to have changed and not read yet. heard: a notice has come (the first comes as
        # soon as they are asked for, for all of a window that is shown; until one has, all of it is read at every look, as
        # on a desktop without them). kept: its own picture, kept between looks. undrawn: what is new since the card was
        # last drawn, whoever looked. drawn: what the card shows now, as paint() says it. bare: the card's own window lost
        # what was drawn in it. again: what was read at a notice since again_at, to be read once more.
        self.hurt, self.heard, self.kept, self.undrawn, self.drawn, self.bare = None, False, None, None, None, True
        self.again, self.again_at = None, 0.0
        self.whole_at, self.took, self.loose = 0.0, 0.0, False     # all of it read last; the last paint's time; memory to give back
        self.reads = {"all": 0, "part": 0, "none": 0}               # looks by what was read of the window (said at the end)
        self.draws = {"all": 0, "part": 0}                          # ...and what was drawn into the card
        # beside: the picture made of the window with the program's dialogs and menus on it, and what it was made of (where
        # everything lay, and their pixels). unlaid: what of the window was read again and is not in that picture yet.
        self.beside, self.unlaid = None, None
        g = self.target.get_geometry()
        self.size = (g.width, g.height)
        self.box, self.rects = (0, 0, g.width, g.height), [(0, 0, g.width, g.height)]   # the canvas: capture() keeps them
        screen = self.dst.screen()
        width, height = a.width or g.width, a.height or g.height
        x = y = 0
        self.replaces = replaced(a.replaces)
        if self.replaces:
            # Where the card window it takes over from is, as large: it is shown just below it, so that what is seen does
            # not change when that one goes.
            try:
                old = self.dst.create_resource_object("window", self.replaces[2])
                og, at = old.get_geometry(), old.translate_coords(screen.root, 0, 0)
                x, y, width, height = -at.x, -at.y, og.width, og.height
            except Exception:  # noqa: BLE001 - it went meanwhile: where a new one goes
                pass
        self.host = screen.root.create_window(
            x, y, width, height, 0, screen.root_depth, X.InputOutput, X.CopyFromParent, background_pixel=BACKDROP,
            event_mask=(X.ButtonPressMask | X.ButtonReleaseMask | X.PointerMotionMask | X.KeyPressMask | X.KeyReleaseMask |
                        X.StructureNotifyMask | X.ExposureMask | X.FocusChangeMask))
        title = a.title.encode()
        self.host.change_property(self.atom(self.dst, "_NET_WM_NAME"), self.atom(self.dst, "UTF8_STRING"), 8, title)
        self.host.change_property(Xatom.WM_NAME, Xatom.STRING, 8, title)       # read as UTF-8 as Xephyr's is
        self.host.set_wm_class("opencode-mirror", "OpenCode-Mirror")
        self.host.change_property(self.atom(self.dst, "_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        self.delete = self.atom(self.dst, "WM_DELETE_WINDOW")
        self.host.set_wm_protocols([self.delete])
        # The card's tags before it is shown: the tiler never takes it for an agent's window of its own (audit).
        utf8 = self.atom(self.dst, "UTF8_STRING")
        self.host.change_property(self.atom(self.dst, "_OPENCODE_CONTROL_DIR"), utf8, 8, str(self.dir).encode())
        self.host.change_property(self.atom(self.dst, "_OPENCODE_CARD"), utf8, 8, self.dir.name.encode())
        if self.replaces:
            self.host.change_property(self.atom(self.dst, "_OPENCODE_REPLACES"), Xatom.CARDINAL, 32, [self.replaces[2]])
            # Not given the keyboard when it is shown (EWMH: user time 0), placed as asked
            self.host.change_property(self.atom(self.dst, "_NET_WM_USER_TIME"), Xatom.CARDINAL, 32, [0])
            # (StaticGravity: the place is the window's own, not its frame's)
            self.host.set_wm_normal_hints(flags=(1 << 0) | (1 << 1) | (1 << 9), x=x, y=y, width=width, height=height,
                                          win_gravity=X.StaticGravity)
        self.host.map()
        self.gc = self.host.create_gc(foreground=BACKDROP)
        self.room, self.picture, self.dirty, self.painted = (width, height), None, True, 0.0
        self.buttons, self.keys, self.lent = set(), {}, {}
        # What comes back when the user is done: the window that was in front ({"active"}), and where the pointer was
        # (put back after SETTLE). front_short: shown only for its pixels (it was minimized), put back after SETTLE.
        self.front, self.pointer_back, self.front_short = None, None, False
        self.last_input, self.shift, self.injected, self.extras = 0.0, False, None, 0
        self.left_at, self.on_stage, self.stage_read, self.input_told = None, None, 0.0, 0.0
        self.replaced_at = None                     # when the host taken over from went (--replaces)
        self.hidden_asked = 0.0                     # when the tray icon was last asked to show the window
        # Input dropped because the window was away: the rest of each gesture whose press was dropped is dropped too (a
        # Ctrl+C whose Ctrl was dropped would reach the program as a plain c), and so is every input event that came in
        # while the window was being shown again (Codex on pull request 64). swallow: ("key"|"button", detail) pressed in
        # the card and not yet let go of; stale: input events already waiting when the window came back.
        self.swallow, self.stale = set(), 0
        self.released, self.caps = {}, False       # lent keys let go of (code -> when); Caps Lock turned off for typing
        self.book = Book(a.source_display)
        # Input read off the card, in order, each key already read as its character: it waits here while the window is
        # brought to the front, and the card is read on meanwhile (a character typed by lending a key for a moment is read
        # while the key still holds it).
        self.queue, self.activating, self.pressed = [], None, set()
        import proxy_pointer
        self.port = proxy_pointer.Port(self.dir, self.host.id, self.cancel_pointer)
        self.taken = None                           # another client's keyboard grab, as seen once per pass of input
        self.owner = self.pid_of(a.window)          # the program's process: its dialogs and menus are its own windows
        # Which of the program's popups holds the keyboard now, as the desktop's X server says it: a keyboard grab sends a
        # FocusIn in grab mode to its window, and its end a FocusOut. Its popups (override-redirect windows of its process:
        # menus, drop-downs) are watched from their creation, so it is known whose grab a failed probe met (Codex on pull
        # request 60: a popup that is merely shown says nothing about who holds the grab).
        self.watched, self.grabbing, self.ended = set(), set(), None
        self.root.change_attributes(event_mask=X.SubstructureNotifyMask)
        for child in self.root.query_tree().children:
            try:
                if child.get_attributes().override_redirect and self.owned(child.id):
                    self.watch(child.id)
            except Exception:  # noqa: BLE001 - gone
                continue
        self.dst.flush()
        self.src.flush()

    # ---- the desktop window ----------------------------------------------------------------------------------------
    def active(self):
        from Xlib import X
        value = self.root.get_full_property(self.atom(self.src, "_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        return int(value.value[0]) if value and len(value.value) else 0

    def activate(self, wid):
        from Xlib import X, protocol
        message = protocol.event.ClientMessage(window=self.src.create_resource_object("window", wid),
                                               client_type=self.atom(self.src, "_NET_ACTIVE_WINDOW"),
                                               data=(32, [2, X.CurrentTime, 0, 0, 0]))
        self.root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        self.src.sync()

    def pid_of(self, wid):
        """The process that made a window, as the X server knows its client (XRes); else what the window says."""
        from Xlib import X
        try:
            from Xlib.ext import res
            ids = self.src.res_query_client_ids([{"client": wid, "mask": res.LocalClientPIDMask}]).ids
            if ids and ids[0].value:
                return int(ids[0].value[0])
        except Exception:  # noqa: BLE001 - no XRes on this server, or the window is gone
            pass
        try:
            value = self.src.create_resource_object("window", wid).get_full_property(self.atom(self.src, "_NET_WM_PID"), X.AnyPropertyType)
            return int(value.value[0]) if value and len(value.value) else None
        except Exception:  # noqa: BLE001
            return None

    def belongs(self, wid):
        """The mirrored window, or a dialog of it (transient for it, directly or through another dialog). Another window of
        the same program (a second document) is not (Codex on pull request 58)."""
        for _ in range(5):
            if not wid:
                return False
            if wid == self.a.window:
                return True
            try:
                leader = self.src.create_resource_object("window", wid).get_wm_transient_for()
            except Exception:  # noqa: BLE001 - gone
                return False
            wid = leader.id if leader else 0
        return False

    def program_has_front(self):
        """Whether the window in front on the desktop is the mirrored one or a dialog of it (a modal one takes the focus)."""
        return self.belongs(self.active())

    def withdrawn(self):
        """Whether the program put its window away (closed to the tray): not minimized, not on the desktop at all."""
        return desktop_tray.window_state(self.src, self.a.window) == "withdrawn"

    def from_tray(self):
        """Input came while the window is away in the tray: none of it goes (it was aimed at the last picture), and the
        program's tray icon is asked to show the window, at most once in HIDDEN_AGAIN."""
        from Xlib import X
        dropped = len(self.queue)
        for item in self.queue:             # presses of the card not let go of yet: the rest of their gesture goes too
            what = ("button" if item["kind"] == "pointer" else "key", item["detail"])
            if item["type"] in (X.ButtonPress, X.KeyPress):
                self.swallow.add(what)
            elif item["type"] in (X.ButtonRelease, X.KeyRelease):
                self.swallow.discard(what)
        self.drop_queue()
        self.activating = None
        self.let_go_of_all("hidden in the tray")
        now = time.monotonic()
        if self.holder() != "human":
            # Only the user's input asks the user's tray icon: a card handed over to an agent drops it and says so (Codex
            # on pull request 64; the feed refuses an agent's request for such a card before it is sent).
            print(json.dumps({"event": "hidden_in_tray", "dropped": dropped, "outcome": "not_the_users"}), flush=True)
            return
        if now - self.hidden_asked < HIDDEN_AGAIN:
            print(json.dumps({"event": "hidden_in_tray", "dropped": dropped, "outcome": "asked_lately"}), flush=True)
            return
        self.hidden_asked = now
        # The desktop session's bus as the systemd user manager holds it (card_open.desktop_session): a host started by a
        # go-live (mirror_relaunch.py) has only its words, not the panel's environment.
        import card_open
        address = card_open.desktop_session().get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        outcome = desktop_tray.show_hidden(lambda: desktop_tray.window_state(self.src, self.a.window), self.owner, address,
                                           f"{self.a.source_display}-{self.a.window}")
        # What the card received while the window was being shown again was aimed at the last picture too: every input
        # event that is waiting now goes nowhere (read in order by the loop, with whatever else is waiting).
        self.dst.sync()
        self.stale = self.dst.pending_events()
        print(json.dumps({"event": "hidden_in_tray", "dropped": dropped, "outcome": outcome}), flush=True)
        self.dirty, self.hurt = True, ALL

    def holder(self):
        """Who holds the card, as its control record says: "human" (the user), "agent", "paused"; None unknown."""
        try:
            return json.loads((self.dir / "control.json").read_text()).get("mode")
        except (OSError, ValueError, AttributeError):
            return None

    def take(self, e, stale=False):
        """One input read off the card, queued as what it means: a key as its character, read now. `stale`: it came while
        the window was being shown again from the tray, and goes nowhere."""
        from Xlib import X
        if stale or self.swallow:
            # Dropped, and what it presses is dropped up to its letting go (nothing is passed on meanwhile: every key and
            # button passed on before was let go of when the input was dropped).
            what = ("button" if e.type in (X.ButtonPress, X.ButtonRelease) else "key", getattr(e, "detail", 0))
            if e.type in (X.ButtonPress, X.KeyPress):
                self.swallow.add(what)
            elif e.type in (X.ButtonRelease, X.KeyRelease):
                self.swallow.discard(what)
            if e.type == X.ButtonRelease:
                self.pressed.discard(e.detail)
            self.last_input = time.monotonic()
            return
        stamp = self.control_stamp()
        # Local interaction takes priority. It never consumes the feed's validation or receipt.
        if getattr(self, "port", None) and (self.port.held or self.port.pending) and e.type in (X.ButtonPress, X.KeyPress):
            self.port.reset()
        if e.type in (X.ButtonPress, X.ButtonRelease, X.MotionNotify):
            if e.type == X.ButtonPress:
                if not self.on_picture(e.event_x, e.event_y):
                    return
                self.pressed.add(e.detail)
            elif e.type == X.ButtonRelease:
                self.pressed.discard(e.detail)
            elif not self.pressed:
                return                      # a pointer passing over the card does not pull the user's pointer away
            else:
                exp = None
            self.queue.append({"kind": "pointer", "type": e.type, "detail": getattr(e, "detail", 0), "x": e.event_x, "y": e.event_y,
                               "stamp": stamp})
        else:
            plain = self.dst.keycode_to_keysym(e.detail, 0)
            symbol = chosen(plain, self.dst.keycode_to_keysym(e.detail, 1), e.state)
            self.queue.append({"kind": "key", "type": e.type, "detail": e.detail, "symbol": symbol, "base": plain, "stamp": stamp})
        self.last_input = time.monotonic()
        self.front_short = False
        if e.type == X.ButtonPress:
            self.left_at = None             # the user is at it again (a press in it is theirs, whoever has the keyboard)
        if self.last_input - self.input_told >= INPUT_TOLD:
            self.input_told = self.last_input
            try:
                write_json(self.dir / "input.json", {"ts": time.time()})
            except OSError:
                pass

    def let_go_of_all(self, why):
        """Every key and button passed on and still down on the desktop, let go of: the card lost the keyboard (its
        release goes elsewhere on the agent screen), or the input was dropped (audit: a held Ctrl on the desktop changes
        every key the user types there)."""
        from Xlib import X
        from Xlib.ext import xtest
        if not self.keys and not self.buttons:
            return
        for code in list(self.keys.values()):
            xtest.fake_input(self.src, X.KeyRelease, code)
            self.give_back(code)
        for button in list(self.buttons):
            xtest.fake_input(self.src, X.ButtonRelease, button)
        print(json.dumps({"event": "let_go", "why": why, "keys": len(self.keys), "buttons": len(self.buttons)}), flush=True)
        self.keys.clear()
        self.buttons.clear()
        self.pressed.clear()
        self.shift = False
        self.queue = [item for item in self.queue if item["type"] not in (3, 5)]
        self.src.sync()

    def control_stamp(self):
        """Who holds the card now, as its control record says (card_open.write_control): input read under one holder is
        not passed on under another (Codex on pull request 58)."""
        try:
            return (self.dir / "control.json").stat().st_mtime_ns
        except OSError:
            return None

    def on_picture(self, x, y):
        """Whether a place in the card shows the window or one of the program's dialogs or menus (not the backdrop beside
        them, nor a corner of the canvas between them)."""
        view = self.view()
        scale, ox, oy, w, h = view
        if not (ox <= x < ox + w and oy <= y < oy + h):
            return False
        px, py = canvas_point(view, self.box, x, y)
        return any(rx <= px < rx + rw and ry <= py < ry + rh for rx, ry, rw, rh in self.rects)

    def flush(self):
        """What waits is passed on once the program's window (or its dialog) is in front on the desktop. When the desktop
        does not bring it there in time, it is dropped (only the letting go of what was passed on still goes): it would
        reach whatever program is in front instead (Codex on pull request 58)."""
        for item in list(self.queue):
            check = item.get("guard")
            if check and (not check.valid(self.room) or self.withdrawn() or item["stamp"] != self.control_stamp()):
                self.queue.remove(item)
                check.finish(False)
        if not self.queue:
            return
        # What waits goes in the order it was read. Only a release of what was passed on that is first in the queue goes
        # at once, whoever is in front: nothing read after it is passed over, and a key is not left held down meanwhile
        # (audit). A release behind a press waits its turn: letting go of every passed-on key first made a held Ctrl
        # with "c down, c up, Ctrl up" a plain c, and a drag ended before its moves (Codex on pull request 59). When
        # the input is dropped, let_go_of_all lets go of everything at once.
        while self.queue and self.passed_release(self.queue[0]):
            self.pass_on(self.queue.pop(0), release_only=True)
        if not self.queue or time.monotonic() < getattr(self, "no_key_until", 0.0):
            return
        # Control changed hands since this input was read: presses of the old holder go, the letting go of what was
        # already passed on still goes (a key or button is never left held down).
        stamp = self.control_stamp()
        stale = [item for item in self.queue if item.get("stamp") != stamp]
        if stale:
            print(json.dumps({"event": "control_changed", "dropped": len(stale)}), flush=True)
            for item in stale:
                if item.get("guard"):
                    item["guard"].finish(False)
                if self.passed_release(item):
                    self.pass_on(item, release_only=True)
            self.queue = [item for item in self.queue if item.get("stamp") == stamp]
            if not self.queue:
                return
        if self.withdrawn():
            self.from_tray()
            return
        if self.front is None:
            self.front = {"active": self.active()}
        elif self.activating is None and not self.program_has_front():
            # Kept in front, and the user went to another window meanwhile (or something else came up): that one is
            # what comes back when they are done here, not the one before it.
            active = self.active()
            if active and not self.belongs(active):
                self.front["active"] = active
        if self.pointer_back is None:
            pointer = self.root.query_pointer()
            self.pointer_back = (pointer.root_x, pointer.root_y)
        if not self.program_has_front():
            now = time.monotonic()
            if self.activating is None:
                self.activate(self.a.window)
                self.activating = now + ACTIVATE_WAIT
                return
            if now < self.activating:
                return
            print(json.dumps({"event": "not_in_front", "active": self.active(), "dropped": len(self.queue)}), flush=True)
            self.drop_queue()
            self.activating = None
            self.let_go_of_all("not in front")
            return
        if self.activating is not None:
            self.activating = None
            time.sleep(0.04)                # raised: let it be drawn on top before the pointer lands
        # Checked again and passed on with the desktop's X server held: nobody (the user, another mirror) can bring
        # another window to the front between the check and the input (Codex on pull request 58; card_input.keys_to
        # holds the agent screen the same way).
        with self.book:                     # the book first, then the server (Book: one order)
            self.inject()

    def inject(self):
        self.taken = None
        self.src.grab_server()
        try:
            if not self.program_has_front():
                self.tries = getattr(self, "tries", 0) + 1
                if self.tries > 3:
                    print(json.dumps({"event": "front_lost", "dropped": len(self.queue)}), flush=True)
                    self.drop_queue()
                    self.tries = 0
                    self.let_go_of_all("front lost")
                return                      # brought forward again on the next pass
            self.tries = 0
            items, self.queue = self.queue, []
            for at, item in enumerate(items):
                if item["type"] == 4 and not self.buttons and self.root.query_pointer().mask & 0x1F00:
                    # The user's own button is down on the desktop (their press in the panel, still held): the press
                    # waits for it to come up, or it would be lost (audit); at most a few seconds.
                    since = getattr(self, "button_wait", None) or time.monotonic()
                    if time.monotonic() - since < 5.0:
                        self.button_wait = since
                        self.queue = items[at:] + self.queue
                        return
                check = item.get("guard")
                if check:
                    if not self.guarded_pointer(check):
                        for rem in items[at + 1:]:
                            if rem.get("guard"):
                                rem["guard"].finish(False, "COVERED")
                        self.queue.extend(i for i in items[at + 1:] if not i.get("guard"))
                        return
                    continue
                self.button_wait = None
                done = self.pass_on(item)
                if done == "covered":
                    for rem in items[at + 1:]:
                        if rem.get("guard"):
                            rem["guard"].finish(False, "COVERED")
                    self.drop_queue()
                    self.let_go_of_all("covered")
                    return
                if done is False:
                    # No key free to lend for a character: it and what comes after wait until a lent key is given back
                    # (forget()), instead of being lost (Codex on pull request 58); looked at again a moment later.
                    # A key lent for a character and held is let go of now when its release waits behind: that release
                    # is what gives a key back, so waiting for it in order would wait for ever (Codex on pull request
                    # 60). Only such keys: they type characters, so the order of their letting go changes nothing,
                    # while a modifier's release keeps its place (pull request 59).
                    # Read in order: a key pressed again behind keeps the release after that press (Codex on pull
                    # request 60, second review: "q up, q down, q up" lost its second release).
                    rest = items[at:] + self.queue
                    held, freeing = {d for d, c in self.keys.items() if c in self.lent.values()}, []
                    for later in rest[1:]:
                        if later["kind"] != "key":
                            continue
                        if later["type"] == 3 and later["detail"] in held:
                            freeing.append(later)
                            held.discard(later["detail"])
                        elif later["type"] == 2:
                            held.discard(later["detail"])
                    for later in freeing:
                        self.pass_on(later, release_only=True)
                    self.queue = [later for later in rest if all(later is not f for f in freeing)]
                    self.no_key_until = time.monotonic() + NO_KEY_WAIT
                    return
        finally:
            self.src.ungrab_server()
            self.src.sync()

    def passed_release(self, item):
        """Whether ITEM lets go of a key or button that was passed on (and so is down on the desktop now)."""
        return item["kind"] == "key" and item["type"] == 3 and item["detail"] in self.keys or \
            item["kind"] == "pointer" and item["type"] == 5 and item["detail"] in self.buttons

    def pass_on(self, item, release_only=False):
        """Passes one input on; False when it has to wait (a character for which no key is free to lend)."""
        if item["kind"] == "pointer":
            return self.pointer(item, release_only)
        return self.key(item, release_only)

    def put_pointer_back(self):
        """The pointer where the user had it, and Caps Lock as it was: a moment after the last input. Only what the mirror
        still holds: a pointer they moved stays where they put it (Codex on pull request 58)."""
        from Xlib import X
        from Xlib.ext import xtest
        if self.pointer_back is None or self.buttons or self.keys:
            return
        pointer = self.root.query_pointer()
        if self.injected is not None and (pointer.root_x, pointer.root_y) == self.injected:
            x, y = self.pointer_back
            xtest.fake_input(self.src, X.MotionNotify, x=x, y=y)
        self.caps_back()
        self.src.sync()
        self.pointer_back, self.injected = None, None

    def put_back(self, why):
        """What was in front before, in front again: when the user is done in the card (IDLE without input, the card left
        or closed), never after every input. Only while the program is in front: a window the user went to stays (Codex on
        pull request 58)."""
        self.put_pointer_back()
        if self.front is None or self.buttons or self.keys:
            return
        if self.front["active"] and self.front["active"] != self.a.window and self.program_has_front():
            try:
                self.activate(self.front["active"])
            except Exception:  # noqa: BLE001 - that window has closed since
                pass
            print(json.dumps({"event": "put_back", "why": why}), flush=True)
        self.src.sync()
        self.front, self.left_at, self.front_short, self.on_stage = None, None, False, None

    def hold(self):
        return SETTLE if self.front_short else IDLE

    def left_stage(self, now):
        """Whether the card was on the stage and another is now (read at most every STAGE_LOOK). Without a tiler (no stage
        was ever written) nothing is left."""
        if now - self.stage_read < STAGE_LOOK:
            return False
        self.stage_read = now
        if not stage.state_path().exists():
            return False
        selected = stage.read_state()["selected"]
        was, self.on_stage = self.on_stage, selected == self.host.id
        return was is True and selected is not None and not self.on_stage

    def done_here(self, now):
        """Why what was in front before comes back now, or None while the user is (or may still be) at it."""
        if now - self.last_input >= self.hold():
            return "idle"
        if self.left_at is not None and now - self.left_at >= LEAVE_GRACE:
            return "the card lost the keyboard"
        if self.left_stage(now):
            return "another card is on the stage"
        return None

    def ours_at(self):
        """Whether what lies under the pointer on the desktop is the program's: its window's frame, a dialog of it, or
        a menu of its process (audit: a notification or the dock over it took the click)."""
        child = self.root.query_pointer().child
        if not child:
            return False
        wid = child.id
        if wid == self.top_level():
            return True
        for window, _ in self.programs_others():
            top = window.id
            try:
                while True:
                    parent = self.src.create_resource_object("window", top).query_tree().parent
                    if not parent or parent.id == self.root.id:
                        break
                    top = parent.id
            except Exception:  # noqa: BLE001
                continue
            if top == wid:
                return True
        return False

    def at(self, x, y):
        """A place in the card as a place on the desktop (on the window, or on a dialog or menu of the program beyond it)."""
        sx, sy = canvas_point(self.view(), self.box, x, y)
        origin = self.target.translate_coords(self.root, 0, 0)
        return sx - origin.x, sy - origin.y

    # ---- input -----------------------------------------------------------------------------------------------------
    def pointer(self, item, release_only=False):
        from Xlib import X
        from Xlib.ext import xtest
        kind, detail = item["type"], item["detail"]
        if kind == X.MotionNotify and not self.buttons:
            return
        if kind == X.ButtonRelease and detail not in self.buttons:
            return                          # its press was not passed on
        if release_only and kind != X.ButtonRelease:
            return
        x, y = self.at(item["x"], item["y"])
        xtest.fake_input(self.src, X.MotionNotify, x=x, y=y)
        self.injected = (x, y)
        if kind == X.ButtonPress and not self.ours_at():
            return "covered"
        if kind == X.ButtonPress:
            self.buttons.add(detail)
            xtest.fake_input(self.src, X.ButtonPress, detail)
        elif kind == X.ButtonRelease:
            self.buttons.discard(detail)
            xtest.fake_input(self.src, X.ButtonRelease, detail)
        self.src.sync()

    def key(self, item, release_only=False):
        from Xlib import X, XK
        from Xlib.ext import xtest
        if item["base"] in (XK.XK_Shift_L, XK.XK_Shift_R):
            self.shift = item["type"] == X.KeyPress
        if item["type"] == X.KeyRelease:
            code = self.keys.pop(item["detail"], None)
            if code is not None:
                xtest.fake_input(self.src, X.KeyRelease, code)
                self.src.sync()
                self.give_back(code)
            return
        symbol = item["symbol"]
        if not symbol or release_only:
            return
        name = keysym_name(symbol)
        if name in ("Caps_Lock", "Shift_Lock"):
            # The agent screen's Caps Lock is its own: what it does to letters is read off the card (chosen()), and the
            # desktop's is turned off while typing (caps_off). Passed on, it would turn the desktop's on or off for good
            # and the next letter would come out in the other case (Codex on pull request 59, the same finding).
            print(json.dumps({"event": "caps_lock_kept"}), flush=True)
            return
        held = {self.src.keycode_to_keysym(c, 0) for c in self.keys.values()}
        alt = held & {XK.XK_Alt_L, XK.XK_Alt_R, XK.XK_Meta_L, XK.XK_Meta_R}
        ctrl = held & {XK.XK_Control_L, XK.XK_Control_R}
        if name in DESKTOP_KEYS or 0x1008FF00 <= symbol <= 0x1008FFFF or \
                alt and (XK.XK_F1 <= symbol <= XK.XK_F35 or symbol in (XK.XK_Tab, XK.XK_ISO_Left_Tab, XK.XK_Escape, XK.XK_space)) or \
                alt and ctrl and name not in MODIFIERS:
            print(json.dumps({"event": "desktop_key_kept", "keysym": symbol}), flush=True)
            return
        if name not in MODIFIERS and self.taken is None:
            self.taken = self.keyboard_taken()      # once per pass of input: a grab tells the program's window of it
        if name not in MODIFIERS and self.taken:
            print(json.dumps({"event": "keyboard_grabbed_elsewhere"}), flush=True)
            return
        name = keysym_name(symbol)
        code = self.src.keysym_to_keycode(symbol)
        levels = (self.src.keycode_to_keysym(code, 0), self.src.keycode_to_keysym(code, 1)) if code else ()
        shifted = bool(code) and levels[0] != symbol and levels[1] == symbol
        if name not in MODIFIERS:
            self.caps_off()
        if code and code not in self.lent.values() and self.lent_by_another(code):
            code = 0                        # another mirror's lent key: it may give it back while this one holds it (PR 58)
        if code:
            # A key lent for this character before, pressed again before it was to be given back: it stays lent while it
            # is held (Codex on pull request 58).
            self.released.pop(code, None)
        if not code or symbol not in levels:
            # Not on a key at all, or only at a level this does not press (AltGr, another group): a key is lent for it.
            code = self.lend(symbol)
            if not code and self.lent:
                return False                # every free key holds a character now: this one waits for one given back
        if not code:
            print(json.dumps({"event": "no_key_for", "keysym": symbol}), flush=True)
            return
        # Shift as the desktop's keyboard needs it for this character, whatever the agent screen's needed (Codex on PR 58):
        # added when the character is on its shifted level, let go of for a moment when it is on its plain one.
        lent = code in self.lent.values()
        wrap = shifted and not self.shift and name not in MODIFIERS
        held = [c for c in self.keys.values() if self.src.keycode_to_keysym(c, 0) in (XK.XK_Shift_L, XK.XK_Shift_R)]
        # Only a character's Shift is the keyboard's business: Shift with a key that types nothing (Shift+Left selects,
        # Ctrl+Shift+Home) is the user's and stays held (Codex on pull request 58).
        printable = 0x20 <= symbol <= 0x7E or 0xA0 <= symbol <= 0xFF or symbol & 0xFF000000 == 0x01000000
        unwrap = held and printable and not shifted and not lent and name not in MODIFIERS
        shift = self.src.keysym_to_keycode(XK.string_to_keysym("Shift_L"))
        if wrap:
            xtest.fake_input(self.src, X.KeyPress, shift)
        for c in held if unwrap else ():
            xtest.fake_input(self.src, X.KeyRelease, c)
        xtest.fake_input(self.src, X.KeyPress, code)
        if wrap or unwrap:
            # Let go of at once, and Shift put back as it was.
            xtest.fake_input(self.src, X.KeyRelease, code)
            if wrap:
                xtest.fake_input(self.src, X.KeyRelease, shift)
            for c in held if unwrap else ():
                xtest.fake_input(self.src, X.KeyPress, c)
            self.give_back(code)
        else:
            self.keys[item["detail"]] = code
        self.src.sync()

    def keyboard_taken(self):
        """Whether another client holds the desktop's keyboard (GNOME Shell's overview, a run dialog, another program's
        menu): keys would reach it, not the program (audit). A menu of the program itself holds the keyboard too while it
        is open (GTK, Qt and Chromium menus do): then the keys are the menu's, and they go (Codex on pull request 59:
        Esc, Return and the arrows were kept from the program's own menus). Whose grab it is, is what the X server said
        to the program's popups (FocusIn in grab mode, not yet ended): only one client holds the keyboard at a time, so
        while that grab stands no other client's can. A grab nobody saw begin (a popup made and grabbed at once, before
        it could be watched) is taken for another client's: the keys are kept, as before (Codex on pull request 60)."""
        from Xlib import X
        try:
            status = self.root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime)
        except Exception:  # noqa: BLE001
            return True
        if status == X.GrabSuccess:
            self.src.ungrab_keyboard(X.CurrentTime)
            return False
        self.read_desktop()                 # its reply came after every event before it: a grab that ended is known now
        for wid in list(self.grabbing):
            try:
                shown = self.src.create_resource_object("window", wid).get_attributes().map_state == X.IsViewable
            except Exception:  # noqa: BLE001 - gone
                shown = False
            if shown:
                print(json.dumps({"event": "keyboard_held_by_the_programs_menu"}), flush=True)
                return False
            self.grabbing.discard(wid)
        return True

    def caps_off(self):
        """Caps Lock of the desktop off while characters are typed into it (they are sent as the agent screen's keyboard
        made them), and back on when the run of input ends (Codex on pull request 58)."""
        from Xlib import X, XK
        from Xlib.ext import xtest
        if self.caps or not self.root.query_pointer().mask & X.LockMask:
            return
        code = self.src.keysym_to_keycode(XK.XK_Caps_Lock)
        if code:
            xtest.fake_input(self.src, X.KeyPress, code)
            xtest.fake_input(self.src, X.KeyRelease, code)
            self.src.sync()
            self.caps = True

    def caps_back(self):
        from Xlib import X, XK
        from Xlib.ext import xtest
        if not self.caps:
            return
        code = self.src.keysym_to_keycode(XK.XK_Caps_Lock)
        if code and not self.root.query_pointer().mask & X.LockMask:
            xtest.fake_input(self.src, X.KeyPress, code)
            xtest.fake_input(self.src, X.KeyRelease, code)
            self.src.sync()
        self.caps = False

    def lent_by_another(self, code):
        try:
            rows = json.loads(self.book.path.read_text())
        except (OSError, ValueError):
            return False
        row = rows.get(str(code))
        return bool(row) and row.get("pid") != os.getpid()

    def lend(self, symbol):
        """A keycode of the desktop's keyboard that has nothing on it, given this one character for a moment (a character
        no key has: Chinese text, a symbol). One lent for it already is used again."""
        if symbol in self.lent:
            self.released.pop(self.lent[symbol], None)
            return self.lent[symbol]
        if LEND_MOST is not None and len(self.lent) >= LEND_MOST:
            return 0
        low, high = self.src.display.info.min_keycode, self.src.display.info.max_keycode
        with self.book as book:
            for code, stray in book.strays():       # what an ended mirror left on the keyboard goes back to nothing
                if self.src.keycode_to_keysym(code, 0) == stray:
                    self.src.change_keyboard_mapping(code, [(0, 0)])
            mapping = self.src.get_keyboard_mapping(low, high - low + 1)
            for offset, row in enumerate(mapping):
                code = low + offset
                if not any(row) and str(code) not in book.rows and code not in self.lent.values():
                    self.src.change_keyboard_mapping(code, [(symbol, symbol)])
                    self.src.sync()
                    book.rows[str(code)] = {"pid": os.getpid(), "symbol": symbol}
                    self.src._update_keymap(code, 1)     # read at once: what comes next in this flush looks it up (Codex on PR 58)
                    self.lent[symbol] = code
                    break
            else:
                return 0
        time.sleep(0.02)
        return code

    def give_back(self, code):
        """A lent key let go of: its character stays on it for LEND_HOLD (forget() clears it then)."""
        if code in self.lent.values():
            self.released[code] = time.monotonic()

    def forget(self, everything=False):
        now = time.monotonic()
        for symbol, code in list(self.lent.items()):
            since = self.released.get(code)
            if everything or (since is not None and now - since >= LEND_HOLD):
                with self.book as book:
                    if book.mine(code):             # never another mirror's key
                        self.src.change_keyboard_mapping(code, [(0, 0)])
                        self.src.sync()
                        del book.rows[str(code)]
                self.src._update_keymap(code, 1)
                del self.lent[symbol]
                self.released.pop(code, None)

    # ---- the picture -----------------------------------------------------------------------------------------------
    def capture(self):
        """The window's own pixels, with the program's dialogs and menus where they lie (they are windows of their own on
        the desktop; Codex on pull request 58), also where they reach beyond the window or are larger than it: the canvas
        is the box round all of them, as far as they are on the desktop's screen (Codex on pull request 59)."""
        from PIL import Image
        from agent_screens import read_pixels
        g = self.target.get_geometry()
        size = (g.width, g.height)
        window = self.pixels(size)
        origin = self.target.translate_coords(self.root, 0, 0)
        tx, ty = -origin.x, -origin.y
        screen = self.root.get_geometry()
        parts, rects = [], [(0, 0, g.width, g.height)]      # rects: in the window's coordinates
        for other, (x, y, w, h) in self.programs_others():
            x0, y0 = max(x, 0), max(y, 0)
            x1, y1 = min(x + w, screen.width), min(y + h, screen.height)
            if x1 <= x0 or y1 <= y0:
                continue
            try:
                raw = read_pixels(other, x0 - x, y0 - y, x1 - x0, y1 - y0)
            except Exception:  # noqa: BLE001 - it closed while it was read
                continue
            parts.append(((x0 - tx, y0 - ty, x1 - x0, y1 - y0), raw))
            rects.append((x0 - tx, y0 - ty, x1 - x0, y1 - y0))
        bx, by = min(r[0] for r in rects), min(r[1] for r in rects)
        box = (bx, by, max(r[0] + r[2] for r in rects) - bx, max(r[1] + r[3] for r in rects) - by)
        self.size, self.box, self.rects, self.extras = size, box, rects, len(parts)
        was, self.beside = self.beside, None
        if not parts:
            return window                   # (box is the window's own: nothing reaches beyond it)
        # The kept picture stays the window's own: its dialogs go over one of their own. They are read at every look (the
        # desktop reports the window's changes, not theirs). Where everything lies as at the last look, the picture made
        # then goes on, and only what is new is laid into it: a clip that played beside an open dialog had all of the card
        # made and drawn again for each of its pictures (70 ms each, half a processor).
        where, laid = (size, box, [rect for rect, _ in parts]), []
        if was is not None and was[0] == where:
            image, before = was[2], was[1]
            if self.unlaid is not None:
                x, y, w, h = self.unlaid
                image.paste(window.crop((x, y, x + w, y + h)), (x - bx, y - by))
                laid.append(self.unlaid)
        else:
            image, before = Image.new("RGB", box[2:], ((BACKDROP >> 16) & 0xFF, (BACKDROP >> 8) & 0xFF, BACKDROP & 0xFF)), [None] * len(parts)
            image.paste(window, (-bx, -by))
            self.undrawn = box              # (all of it is new, whoever draws it next)
        for (rect, raw), old in zip(parts, before):
            if raw != old:
                self.undrawn = joined(self.undrawn, rect)
            elif not any(meet(rect, other) for other in laid):
                continue
            image.paste(Image.frombytes("RGB", rect[2:], raw, "raw", "BGRX"), (rect[0] - bx, rect[1] - by))
            laid.append(rect)               # (what lies above this one is laid over it again)
        self.unlaid, self.beside = None, (where, [raw for _, raw in parts], image)
        return image

    def pixels(self, size):
        """The window's own picture as it is now, kept between looks: only what the desktop said had changed is read again
        (as card_view.Watch.picture does for the cards of the agents' screen). All of it is read at every look on a desktop
        that says nothing (no DAMAGE), when its size changed, and once in UNWATCHED_LOOK seconds whatever was said (what an
        unwatched card is drawn from anyway)."""
        from PIL import Image
        from agent_screens import read_into
        if self.damage is not None:
            self.src.sync()                 # every notice sent before this look began has come...
            self.read_desktop()             # ...and is counted
            # From here on a change is reported again: nothing drawn while this is read is missed
            self.src.damage_subtract(self.damage)
        said, self.hurt = self.hurt, None
        now, hurt = time.monotonic(), said
        # A graphics card may finish a change after the desktop has said it: what was read at such a word is read once more
        # a LOOK later (as everything was every LOOK before), so that a half-drawn end of a motion does not stay.
        if self.again is not None and now - self.again_at >= LOOK:
            hurt, self.again = joined(said, self.again), None
        if said is not None:
            self.again, self.again_at = joined(self.again, said), now if self.again is None else self.again_at
        whole = self.kept is None or self.kept.size != size or not self.heard or \
            now - self.whole_at >= card_watch.UNWATCHED_LOOK
        rect = (0, 0, *size) if whole else card_view.clip(hurt, size) if hurt else None
        if rect is None:
            if not self.viewable():
                self.hurt = ALL             # it went without a word about its pixels: what is kept is not what it shows now
                raise LookupError("the window is not shown")
            self.reads["none"] += 1
            return self.kept
        image = self.kept if self.kept is not None and self.kept.size == size else Image.new("RGB", size)
        try:
            read_into(image, self.target, *rect)
        except Exception:
            self.hurt = ALL                 # resized or closed while it was read: all of it at the next look
            raise
        self.kept, self.loose = image, True
        if rect == (0, 0, *size):
            self.whole_at = now
        self.undrawn, self.unlaid = joined(self.undrawn, rect), joined(self.unlaid, rect)
        self.reads["all" if rect == (0, 0, *size) else "part"] += 1
        return image

    def view(self):
        """Where the canvas lies in the card now: place()'s (scale, x, y, width, height)."""
        return place(self.size, self.box, self.room)

    def top_level(self):
        """The window on the root that holds the mirrored one (its frame on a desktop with decorations)."""
        wid = self.a.window
        try:
            while True:
                parent = self.src.create_resource_object("window", wid).query_tree().parent
                if not parent or parent.id == self.root.id:
                    return wid
                wid = parent.id
        except Exception:  # noqa: BLE001
            return self.a.window

    def programs_others(self):
        """The program's other windows that are shown, bottom to top: its dialogs (managed) and its menus and tooltips
        (override-redirect, straight on the root window), as (window, (x, y, width, height)) on the desktop."""
        from Xlib import X
        if self.owner is None:
            return []
        found, seen = [], {self.a.window}
        listed = self.root.get_full_property(self.atom(self.src, "_NET_CLIENT_LIST_STACKING"), X.AnyPropertyType)
        managed = list(listed.value) if listed else []
        # Only what lies above the window: one of the program's windows under it never covers it (Codex on pull request 58).
        managed = managed[managed.index(self.a.window) + 1:] if self.a.window in managed else []
        loose = [w.id for w in self.root.query_tree().children]
        top = self.top_level()
        loose = loose[loose.index(top) + 1:] if top in loose else []
        for wid in [*managed, *loose]:
            if wid in seen:
                continue
            seen.add(wid)
            try:
                window = self.src.create_resource_object("window", wid)
                attributes = window.get_attributes()
                listed_managed = wid in managed
                # A window the window manager lists is judged as one of its dialogs, also where it is a child of the root
                # (a desktop whose window manager does not reparent; Codex on pull request 58). Only what the root holds
                # and nobody lists has to be override-redirect: a menu or tooltip of the process.
                if attributes.map_state != X.IsViewable or (not listed_managed and not attributes.override_redirect):
                    continue
                if not (self.belongs(wid) if listed_managed else self.pid_of(wid) == self.owner):
                    continue
                g, at = window.get_geometry(), window.translate_coords(self.root, 0, 0)
                found.append((window, (-at.x, -at.y, g.width, g.height)))
            except Exception:  # noqa: BLE001 - it closed while it was read
                continue
        return found

    def card_canvas(self):
        from PIL import Image
        try:
            image = self.capture()
        except Exception:  # noqa: BLE001
            return None
        if image is None:
            return None
        scale, ox, oy, w, h = self.view()
        shown = image if scale == 1.0 else shrunk(image, (w, h))
        canvas = Image.new("RGB", self.room, ((BACKDROP >> 16) & 0xFF, (BACKDROP >> 8) & 0xFF, BACKDROP & 0xFF))
        canvas.paste(shown, (ox, oy))
        return canvas

    def verify_expect(self, exp):
        if not (exp or {}).get("patches"):
            return True
        return card_view.verify_patches(self.card_canvas(), exp)

    def cancel_pointer(self, button):
        if button in self.buttons:
            from Xlib import X
            from Xlib.ext import xtest
            xtest.fake_input(self.src, X.ButtonRelease, button)
            self.buttons.discard(button)
            self.src.sync()

    def guarded_pointer(self, check):
        """Called with the desktop server held, in the same queue as human input."""
        from Xlib import X
        d = check.data
        action, button = d["action"], d["button"]
        x, y = d["point"]
        start = action in ("down", "click", "wheel")
        try:
            # A press can redraw its button. A release at the press point without
            # any drag must only lift that button, never synthesize another move.
            if (action == "up" and check.valid(self.room) and button in self.buttons
                    and (getattr(self, "guarded_origin", None) == (x, y) or
                         getattr(self, "guarded_draw", None) == (x, y))):
                self.guarded_draw = None
                self.cancel_pointer(button)
                self.src.sync()
                check.finish(True)
                return True
            self.guarded_origin = None
            if (not check.valid(self.room) or (self.buttons if start else button not in self.buttons)
                    or self.swallow or not self.program_has_front() or self.withdrawn()
                    or self.root.query_pointer().mask & 0x1f00 and start
                    or not self.verify_expect(d) or not self.on_picture(x, y) or not check.valid(self.room)):
                check.finish(False)
                return
            kind = X.ButtonPress if start else X.MotionNotify if action == "move" else X.ButtonRelease
            event = dict(kind="pointer", x=x, y=y, detail=button, type=kind)
            if self.pointer(event) == "covered":
                check.finish(False, "COVERED")
                return
            if action == "down":
                self.guarded_origin = (x, y)
                self.guarded_draw = (x, y) if d.get("drawing") is True else None
            elif action == "move" and getattr(self, "guarded_draw", None) is not None:
                # Only a release in place after a verified move may ignore pixels redrawn by the stroke.
                self.guarded_draw = (x, y)
            if action in ("click", "wheel"):
                self.pointer(dict(event, type=X.ButtonRelease))
            if action == "click":
                # Under the same server grab, the application cannot process a redraw between clicks.
                # The owner and channel may still go away. Never retry a partially delivered sequence.
                for _ in range(1, d.get("clicks", 1)):
                    time.sleep(0.02)
                    if not check.valid(self.room) or self.pointer(event) == "covered":
                        check.finish(False, "INPUT_RESULT_UNKNOWN")
                        return
                    self.pointer(dict(event, type=X.ButtonRelease))
            self.last_input = time.monotonic()
            check.finish(True)
            return True
        except Exception:
            self.cancel_pointer(button)
            check.finish(False, "INPUT_RESULT_UNKNOWN")

    def drop_queue(self):
        for item in self.queue:
            if item.get("guard"):
                item["guard"].finish(False)
        self.queue = []

    def paint(self):
        """Draws the window into the card. True when what the card shows is the window as it was read just now (not the
        last picture kept because the window is away or could not be read): only that is said to be fresh (card_watch.py).
        All of the card is drawn when it shows something else than before (another size or place, a dialog or menu that
        came, went or moved, the window away) or lost its picture; else only what is new in the picture (the desktop says
        what changed: pixels(), capture()), and nothing when nothing is."""
        began = time.monotonic()
        away = self.picture is not None and self.withdrawn()
        fresh = not away
        self.captured = time.time()                 # when this capture began (card_watch.stamp_refresh)
        try:
            # Away in the tray: what the desktop still hands out for it is not on the screen; its last picture, dimmed.
            image = self.picture if away else self.capture()
        except Exception:  # noqa: BLE001 - minimized or between sizes: the last picture stays
            image, fresh = self.picture, False
        if image is None:
            # Nothing to show yet (still minimized): looked at again in LOOK, not at once and again (Codex on PR 58).
            self.painted, self.dirty = time.monotonic(), False
            return False
        self.picture = image
        view = self.view()
        # alone: the canvas is the window's own picture (no dialog or menu beside it).
        alone = image is self.kept
        showing, part = (view, away, self.size, self.box, alone), None
        if fresh and self.undrawn is not None:      # (in the window's coordinates; the picture begins where the canvas does)
            x, y, w, h = self.undrawn
            part, self.undrawn = card_view.clip((x - self.box[0], y - self.box[1], w, h), self.box[2:]), None
        if self.bare or showing != self.drawn:
            self.draw(image, view, None, away)
        elif part is not None:
            self.draw(image, view, part, away)
        elif fresh:
            self.rest()                             # what the card shows stands still
        self.drawn, self.bare = showing, False
        self.painted, self.dirty = time.monotonic(), False
        self.took = self.painted - began
        return fresh

    def rest(self):
        """What the last pictures took goes back to the system (agent_screens.trim_memory): when the window stands still,
        and after each look at a card nobody watches (the next one is UNWATCHED_LOOK away)."""
        if self.loose:
            from agent_screens import trim_memory
            trim_memory()
            self.loose = False

    def draw(self, image, view, part, away):
        """IMAGE into the card where VIEW says: all of it and the card's empty sides (PART None), or only the box PART
        (x, y, width, height) of the window with what changes around it when the picture is made smaller (REACH)."""
        from Xlib import X
        scale, ox, oy, w, h = view
        x0, y0, x1, y1 = 0, 0, w, h
        if part is not None and scale == 1.0:
            x0, y0, x1, y1 = part[0], part[1], part[0] + part[2], part[1] + part[3]
        elif part is not None:
            fx, fy = image.size[0] / w, image.size[1] / h
            x0, y0 = max(0, int(part[0] / fx) - REACH), max(0, int(part[1] / fy) - REACH)
            x1, y1 = min(w, int((part[0] + part[2]) / fx) + 1 + REACH), min(h, int((part[1] + part[3]) / fy) + 1 + REACH)
        whole = (x0, y0, x1, y1) == (0, 0, w, h)
        if scale == 1.0:
            shown = image if whole else image.crop((x0, y0, x1, y1))
        else:
            shown = shrunk(image, (w, h), None if whole else (x0, y0, x1, y1))
        if away:
            shown = shown.point(lambda v: int(v * HIDDEN_DIM))
        data = shown.tobytes("raw", "BGRX")
        width = x1 - x0
        rows = max(1, PUT_BYTES // (width * 4))
        if part is None:
            self.host.fill_rectangle(self.gc, 0, 0, self.room[0], oy)
            self.host.fill_rectangle(self.gc, 0, oy + h, self.room[0], self.room[1] - oy - h)
            self.host.fill_rectangle(self.gc, 0, oy, ox, h)
            self.host.fill_rectangle(self.gc, ox + w, oy, self.room[0] - ox - w, h)
        for top in range(0, y1 - y0, rows):
            n = min(rows, y1 - y0 - top)
            self.host.put_image(self.gc, ox + x0, oy + y0 + top, width, n, X.ZPixmap, self.dst.screen().root_depth, 0,
                                data[top * width * 4:(top + n) * width * 4])
        self.dst.flush()
        self.loose = True
        self.draws["all" if part is None else "part"] += 1

    # ---- the loop --------------------------------------------------------------------------------------------------
    def run(self, stop):
        from Xlib import X
        write_json(self.dir / "host.json", {"pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.host.id],
                                             **self.port.record(),
                                             "mirror": {"display": self.a.source_display, "window": self.a.window}})
        if self.active() != self.a.window and not self.viewable():
            # Minimized: shown once, so that its pixels are there to take; what was in front comes back after SETTLE.
            pointer = self.root.query_pointer()
            self.front, self.pointer_back, self.front_short = {"active": self.active()}, (pointer.root_x, pointer.root_y), True
            self.activate(self.a.window)
            deadline = time.monotonic() + ACTIVATE_WAIT
            while not self.viewable() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.last_input = time.monotonic()
        fresh = self.paint()
        self.seen, self.stamped = False, time.monotonic()   # (card_watch.py) watched at the last pass; when "fresh" was said
        if fresh:
            self.dst.sync()
            card_watch.stamp_refresh(self.dir, self.captured)
        while not stop:
            now = time.monotonic()
            # Pictures only while someone looks at the card (card_watch.py); unwatched, the window's changes are noted
            # (dirty) and drawn once someone comes, and the picture is refreshed once in UNWATCHED_LOOK seconds. Asked at
            # least every WATCH_ASK, so a viewer who comes gets the window's picture at once.
            seen = card_watch.watched(self.dir)
            look = (LOOK_OPEN if self.extras else LOOK) if seen else card_watch.UNWATCHED_LOOK
            wait = max(0.0, look - (now - self.painted))
            if self.dirty and seen:
                # (no sooner than the last picture took to make: half of the time at most goes into pictures, also of a
                # large window that changes all over, and the desktop's X server is asked for no more than that)
                wait = max(0.0, max(FRAME, self.took) - (now - self.painted))
            if not seen:
                wait = min(wait, WATCH_ASK)
            if self.released:
                wait = min(wait, LEND_HOLD / 3)
            if self.queue:
                wait = min(wait, 0.02)          # the window is on its way to the front
            if not self.buttons and not self.keys and not self.queue:
                # Held input is put back only when let go of: no wake-up for it meanwhile (Codex on pull request 58).
                if self.pointer_back is not None:
                    wait = min(wait, max(0.0, SETTLE - (now - self.last_input)))
                if self.front is not None:
                    wait = min(wait, max(0.0, self.hold() - (now - self.last_input)), STAGE_LOOK)
                    if self.left_at is not None:
                        wait = min(wait, max(0.0, LEAVE_GRACE - (now - self.left_at)))
            if self.replaced_at is not None:
                wait = min(wait, max(0.0, REPLACES_KEEP - (now - self.replaced_at)))
            if self.src.pending_events() == 0 and self.dst.pending_events() == 0:
                select.select([self.src.fileno(), self.dst.fileno(), *self.port.fds()], [], [], min(wait, 0.1) if self.port.held else wait)
            self.read_desktop()
            if self.ended:
                return self.ended
            while self.dst.pending_events():
                e = self.dst.next_event()
                stale = self.stale > 0
                self.stale -= 1 if stale else 0
                if e.type in (X.ButtonPress, X.ButtonRelease, X.MotionNotify, X.KeyPress, X.KeyRelease):
                    self.take(e, stale)
                elif e.type == X.ConfigureNotify and (e.width, e.height) != self.room:
                    self.room, self.dirty, self.bare = (e.width, e.height), True, True
                elif e.type == X.Expose:
                    self.dirty = self.bare = True
                elif e.type == X.FocusOut and e.mode == X.NotifyNormal and e.detail != X.NotifyInferior:
                    self.let_go_of_all("the card lost the keyboard")
                    self.swallow = {w for w in self.swallow if w[0] == "button"}     # its keys' releases go elsewhere now
                    if self.left_at is None:
                        self.left_at = time.monotonic()
                elif e.type == X.FocusIn and e.mode in (X.NotifyNormal, X.NotifyWhileGrabbed) and \
                        e.detail not in (X.NotifyInferior, X.NotifyPointer):
                    self.left_at = None
                elif e.type == X.MappingNotify:
                    # A character typed by lending a key for a moment (xdotool, card_input): read with the map it was sent with.
                    self.dst.refresh_keyboard_mapping(e)
                elif e.type == X.ClientMessage and e.data[1][0] == self.delete:
                    return "closed"
                elif e.type == X.DestroyNotify and e.window.id == self.host.id:
                    return "closed"
            if self.released:
                self.forget()
            if (self.keys or self.buttons) and time.monotonic() - self.last_input > HELD_MOST:
                self.let_go_of_all("held too long")
            if self.swallow and time.monotonic() - self.last_input > HELD_MOST:
                self.swallow = set()        # a letting go that never came (as for keys held too long)
            check = self.port.poll(self.room)
            if check:
                if self.swallow or self.pressed or self.withdrawn() or self.stale:
                    check.finish(False)
                else:
                    self.queue.append(dict(kind="guarded", type=X.ButtonPress if not self.port.held else X.MotionNotify,
                                           detail=check.data["button"], stamp=self.control_stamp(), guard=check))
            self.flush()
            now = time.monotonic()
            if not self.queue and not self.buttons and not self.keys:
                if self.pointer_back is not None and now - self.last_input >= SETTLE:
                    self.put_pointer_back()
                if self.front is not None:
                    why = self.done_here(now)
                    if why:
                        self.put_back(why)
            if self.replaced_at is not None and now - self.replaced_at >= REPLACES_KEEP:
                # (a later window may get that id: it must not be taken for the one replaced)
                self.host.delete_property(self.atom(self.dst, "_OPENCODE_REPLACES"))
                self.dst.flush()
                self.replaced_at = None
            seen = card_watch.watched(self.dir)
            look = (LOOK_OPEN if self.extras else LOOK) if seen else card_watch.UNWATCHED_LOOK
            first = seen and not self.seen          # someone came: the window and its dialogs as they are now, at once
            self.seen = seen
            if first or seen and self.dirty and now - self.painted >= max(FRAME, self.took) or now - self.painted >= look:
                if self.paint() and (first or time.monotonic() - self.stamped >= card_watch.REFRESH_STAMP):
                    self.dst.sync()                 # drawn on the agent screen before it is said to be fresh
                    self.stamped = time.monotonic()
                    card_watch.stamp_refresh(self.dir, self.captured)
                if not seen:
                    self.rest()
        return "handed over" if "handover" in stop else "stopped"

    def read_desktop(self):
        """What the desktop's X server has said, read: also in the middle of a pass of input, before a failed keyboard
        probe is judged (the end of the program's grab may wait there)."""
        from Xlib import X
        while self.src.pending_events():
            e = self.src.next_event()
            if self.damage is not None and e.type == self.src.extension_event.DamageNotify:
                # (its box grows until pixels() has read it and says so to the desktop)
                self.hurt = joined(self.hurt, (e.area.x, e.area.y, e.area.width, e.area.height))
                self.dirty = self.heard = True
            elif e.type == X.DestroyNotify and e.window.id == self.a.window:
                self.ended = "gone"
            elif e.type == X.CreateNotify:
                if e.override and self.owned(e.window.id):
                    self.watch(e.window.id)
            elif e.type in (X.FocusIn, X.FocusOut) and e.mode == X.NotifyNormal and \
                    (e.window.id in self.watched or e.window.id == self.a.window):
                # A focus change in normal mode happens only while nobody holds the keyboard: whatever grab was recorded
                # has ended. A grab on the window that has the focus ends with no focus event at all (the X protocol
                # makes the ungrab a move from the grab window to the focus, here the same), so this is how its end is
                # known (Codex on pull request 60, third review).
                self.grabbing.clear()
            elif e.type == X.FocusIn and e.window.id in self.watched:
                # Only a grab's own FocusIn, on its window: NotifyWhileGrabbed is a SetInputFocus while someone (anyone)
                # holds the keyboard, and the virtual details are for ancestors of another window (Codex on pull request
                # 60, second review). A grab moved to another of the program's windows is a NotifyGrab on that one.
                if e.mode == X.NotifyGrab and e.detail in (X.NotifyAncestor, X.NotifyInferior, X.NotifyNonlinear):
                    self.grabbing.add(e.window.id)
            elif e.type == X.FocusOut and e.window.id in self.watched:
                if e.mode in (X.NotifyGrab, X.NotifyUngrab) and e.detail != X.NotifyPointer:
                    self.grabbing.discard(e.window.id)     # the grab ended, or moved to another window
            elif e.type in (X.UnmapNotify, X.DestroyNotify) and e.window.id in self.watched:
                self.grabbing.discard(e.window.id)     # a grab ends with its window shown no more
                if e.type == X.DestroyNotify:
                    self.watched.discard(e.window.id)
            elif e.type == X.ConfigureNotify and e.window.id == self.a.window:
                self.dirty = True
            elif e.type == X.MappingNotify:
                self.src.refresh_keyboard_mapping(e)

    def owned(self, wid):
        """Whether a window is the program's process's: never when that process is not known (both unknown is not the same;
        Codex on pull request 60, second review), as programs_others() holds."""
        return self.owner is not None and self.pid_of(wid) == self.owner

    def watch(self, wid):
        """A popup of the program: its focus events (a grab's beginning and end) and its going are read from now on."""
        from Xlib import X, error
        self.src.create_resource_object("window", wid).change_attributes(
            event_mask=X.FocusChangeMask | X.StructureNotifyMask, onerror=error.CatchError(error.BadWindow))
        self.watched.add(wid)

    def viewable(self):
        from Xlib import X
        try:
            return self.target.get_attributes().map_state == X.IsViewable
        except Exception:  # noqa: BLE001
            return False

    # ---- a new release takes over ---------------------------------------------------------------------------------
    def take_over(self, stop=()):
        """--replaces: the host shown until now goes, and this one is the card from then on (mirror_relaunch.py). None when
        it is done; else why this one ends: "replace_failed" (told to stop while that host still runs, which keeps the
        card: nothing of this one is written), or what ended that one meanwhile ("closed", "gone": the card ends with it).
        Once asked to go, that host goes sooner or later (a stopped process takes the signal when it runs again), so this
        one waits for it as long as it runs, never only for a while (Codex on pull request 63)."""
        from Xlib import X, protocol
        pid, start, old = self.replaces
        began = time.time()
        self.paint()
        # Just below the window it takes over from: when that one goes, this one is what is seen there.
        try:
            message = protocol.event.ClientMessage(window=self.host, client_type=self.atom(self.dst, "_NET_RESTACK_WINDOW"),
                                                   data=(32, [2, old, X.Below, 0, 0]))
            self.dst.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            self.dst.sync()
        except Exception:  # noqa: BLE001 - that window went meanwhile
            pass
        if running(pid, start):
            os.kill(pid, signal.SIGUSR1 if self.a.handover else signal.SIGTERM)
            asked, told = time.monotonic(), False
            while not gone_within(pid, start, 0.5):
                if stop:
                    print(json.dumps({"event": "replace_failed", "why": "stopped before the host taken over from went",
                                      "pid": pid}), flush=True)
                    return "replace_failed"
                if not told and time.monotonic() - asked >= TAKEOVER_WAIT:
                    told = True             # said once; it goes on waiting (mirror_relaunch reports it as pending)
                    print(json.dumps({"event": "takeover_waiting", "why": "the host taken over from has not gone yet",
                                      "pid": pid}), flush=True)
                while self.dst.pending_events():
                    self.dst.next_event()   # (its hidden window's own news: nothing to act on before it is the card)
        # One host takes over, never two: whoever is the card is settled under a lock, and host.json says so at once
        # (Codex on pull request 63: two replacements waiting for the same old host both took over).
        lock = os.open(self.dir / "takeover.lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = read_json(self.dir / "host.json")
            if record.get("pid") not in (pid, os.getpid()) and isinstance(record.get("pid"), int) and \
                    running(record["pid"], record.get("start")):
                print(json.dumps({"event": "replace_failed", "why": "another host took over", "pid": record["pid"]}), flush=True)
                return "replace_failed"
            write_json(self.dir / "host.json", {"pid": os.getpid(), "start": start_of(os.getpid()), "windows": [self.host.id],
                                                 "mirror": {"display": self.a.source_display, "window": self.a.window}})
        finally:
            os.close(lock)
        end = read_json(self.dir / "app-exit.json")
        if isinstance(end.get("at"), (int, float)) and end["at"] >= began - 1 and end.get("why") in ("closed", "gone"):
            print(json.dumps({"event": "replaced_ended", "why": end["why"]}), flush=True)
            return end["why"]
        handed = read_json(self.dir / "handover.json")
        for name in ("app-exit.json", "handover.json"):
            try:
                (self.dir / name).unlink()
            except OSError:
                pass
        if handed.get("pid") == pid and handed.get("start") == start and handed.get("window") == self.a.window:
            # What it held: the program stays in front, and what was in front before still comes back when the user is done
            now = time.monotonic()
            front = handed.get("front")
            self.front = front if isinstance(front, dict) and isinstance(front.get("active"), int) else None
            self.pointer_back = tuple(handed["pointer_back"]) if isinstance(handed.get("pointer_back"), list) else None
            self.injected = tuple(handed["injected"]) if isinstance(handed.get("injected"), list) else None
            self.front_short, self.caps = bool(handed.get("short")), bool(handed.get("caps"))
            since = handed.get("since")
            self.last_input = now - (min(max(float(since), 0.0), IDLE) if isinstance(since, (int, float)) else 0.0)
        # (drawn again: a picture put into a window that is not shown yet is lost, and so is the word that it was, above)
        self.replaced_at, self.bare, self.dirty = time.monotonic(), True, True
        update_card(self.dir, xid=self.host.id)
        print(json.dumps({"event": "took_over", "from": pid, "handed": bool(handed), "front": self.front is not None}), flush=True)
        return None

    def hand_over(self):
        """SIGUSR1: what this host holds, written for the one that takes over (DIR/handover.json); the program stays in
        front and the pointer where it is. Keys and buttons still down are let go of (close)."""
        write_json(self.dir / "handover.json", {
            "pid": os.getpid(), "start": start_of(os.getpid()), "window": self.a.window, "at": time.time(),
            "front": self.front, "pointer_back": list(self.pointer_back) if self.pointer_back else None,
            "injected": list(self.injected) if self.injected else None, "short": self.front_short, "caps": self.caps,
            "since": time.monotonic() - self.last_input})

    def close(self, handover=False):
        if getattr(self, "port", None):
            self.port.close()
        try:
            for code in list(self.keys.values()):
                from Xlib import X
                from Xlib.ext import xtest
                xtest.fake_input(self.src, X.KeyRelease, code)
            for button in list(self.buttons):
                from Xlib import X
                from Xlib.ext import xtest
                xtest.fake_input(self.src, X.ButtonRelease, button)
            self.keys.clear()
            self.buttons.clear()
            self.forget(everything=True)
            if handover:
                self.hand_over()
            else:
                self.put_back("closed")
                self.caps_back()
            if self.redirected:
                from Xlib.ext import composite
                self.target.composite_unredirect_window(composite.RedirectAutomatic)
                self.src.sync()
        except Exception:  # noqa: BLE001 - the desktop may be gone
            pass
        for d in (self.src, self.dst):
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass


def replaced(value):
    """--replaces PID:START:WINDOW as (pid, start, window), or None."""
    try:
        pid, start, window = value.split(":")
        return int(pid), int(start), int(window, 0)
    except (AttributeError, ValueError):
        return None


def running(pid, start):
    """Whether the process PID that started at START runs (an ended one whose parent has not read its end yet has gone)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]) == start and fields[0] not in ("Z", "X")
    except (OSError, ValueError, IndexError):
        return False


def gone_within(pid, start, seconds):
    """Whether a process (known by its start, as ids are used again) has gone within SECONDS."""
    deadline = time.monotonic() + seconds
    try:
        fd = os.pidfd_open(pid)
    except OSError as error:
        if error.errno == errno.ESRCH:
            return True
        fd = None
    try:
        while time.monotonic() < deadline:
            if not running(pid, start):
                return True
            if fd is not None:
                select.select([fd], [], [], min(0.05, max(0.0, deadline - time.monotonic())))
            else:
                time.sleep(0.05)
        return not running(pid, start)
    finally:
        if fd is not None:
            os.close(fd)


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def update_card(directory, **changes):
    """What card.json says, changed as cards.update_card changes it (under its lock)."""
    path = Path(directory) / "card.json"
    try:
        lock = os.open(path.with_name("card.json.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            write_json(path, {**read_json(path), **changes})
    finally:
        os.close(lock)


def start_of(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--host-display", required=True)
    p.add_argument("--host-xauthority", default="")
    p.add_argument("--source-display", required=True)
    p.add_argument("--source-xauthority", default="")
    p.add_argument("--window", required=True, type=lambda v: int(v, 0))
    p.add_argument("--width", type=int, default=0)
    p.add_argument("--height", type=int, default=0)
    p.add_argument("--replaces", default="", help="PID:START:WINDOW of the host this one takes over from (mirror_relaunch.py)")
    p.add_argument("--handover", action="store_true", help="that host hands over what it holds (SIGUSR1), not only ends (SIGTERM)")
    a = p.parse_args()
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    signal.signal(signal.SIGUSR1, lambda *_: stop.append("handover"))
    why, mirror = "failed", None
    try:
        mirror = Mirror(a)
        why = (mirror.take_over(stop) if mirror.replaces else None) or mirror.run(stop)
    finally:
        if mirror is not None:
            mirror.close(handover=why == "handed over")
        if why != "replace_failed":         # (the host it was to take over from keeps the card: its records stand)
            write_json(Path(a.dir) / "app-exit.json", {"code": 0 if why != "failed" else 1, "shown": mirror is not None,
                                                        "mirror": True, "why": why, "at": time.time()})
        print(json.dumps({"event": "mirror_end", "why": why, **({"reads": mirror.reads, "draws": mirror.draws} if mirror is not None else {})}), flush=True)


if __name__ == "__main__":
    main()
