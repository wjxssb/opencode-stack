#!/usr/bin/env python3
"""The agents' private screen, kept tidy and shown to the user in one window (2026-11-08).

The agents' browsers and apps run on a private X screen (:418), so they never take the user's mouse or keyboard.
This service lays out their windows there as cards and, when an agent window appears while the user has no view
open, opens the one "Agent 屏幕" window (opencode-agent-view --background) without taking the keyboard. In that window
the user watches every step and, at any time, takes over or hands back.

A card is a window plus its control bar. Every agent GUI that follows capkit's control protocol (capkit gui_host,
visual-sandbox) runs a bar titled "控制 · <title>" for its window titled "<title>" (capkit: "<title> [WxH @Sx]"). A
window whose title changes (the agent Chrome: the page's title) is tagged instead: its server sets _OPENCODE_CARD=<id>
and _OPENCODE_CONTROL_DIR=<its control directory> on it, and this service starts the bar for it (--card <id>), so the
pair holds whatever the page is called. The bar shows who operates the window and switches it (我来操作 / 交还
Agent); here it becomes the window's header: placed directly above it at the same width, with the window's own
title bar dropped. Windows without a bar keep their title bar; dialogs (transient windows) stay where their app put them.

Every card has the whole stage: the screen beside the side panel (2026-11-10, the user: windows "一直在重叠 覆盖 压缩，
要求能无限并发多任务，都不影响"; the tiles of 2026-11-09 shrank with every window, and one-size sandbox windows larger
than their tile covered their neighbours). One card is on the stage; the others have the same place and size and keep
working under a curtain, a window of ours as large as the stage: the X server draws every window off-screen
(Composite), so a covered window is whole for the side panel's pictures and the screen journal, and Chrome keeps
rendering it (uncomposited, Chrome stops a page whose window is fully covered). The window on the stage, its bar and
the side panel are in the window manager's upper layer, so no other window can come up over them. The side panel
(side_panel.py) shows every window as a small live picture: a click puts it on the stage, × closes it (stage.py).
A window that just opened goes on the stage by itself when the user left that on, and so does one whose agent asks
the user for a step or asks for it to be shown; never while the user operates the window on the stage. The panel
also holds the screen's resolution and interface scale (screen_settings.py). The screen is as large as the Agent 屏幕
window, 1:1 so nothing is scaled or blurred, or the size the user or an agent chose. Every change of the screen, of
what is on the stage and every window the user closes is journaled with who, why, from and to.

Only the button changes who operates a window (2026-11-09, the user: no program guessing from clicks or typing).
While the agent holds a card, a shield (an invisible input-only window) lies over it: the user's clicks and keys do
not reach the app, and a click there lights up 「我来操作」 on the bar. When the user holds the card the shield is
gone and the window has the keyboard.

It replaces the per-window mirrors of 2026-11-07: they popped up a window per agent window, three different viewers
showed the same screen, and closing a mirror closed the agent's real window (an Apple checkout tab was lost that way).
Closing the view never touches the agent screen; after the user closes it, new agent windows leave it closed for
REOPEN_AFTER seconds. The view runs in its own systemd scope, so restarting this service never closes it.
"""
import argparse
import ctypes
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import card_watch  # noqa: E402
import panel_watchers  # noqa: E402
import started_by  # noqa: E402
import user_scopes  # noqa: E402
import screen_settings  # noqa: E402
import stage  # noqa: E402

OPENING = threading.Lock()
POLL = 0.35
SETTLE = 0.05                # to the next pass when this one only prepared it (a new window loses its title bar first)
VIEW_EVERY = 2.0               # how often the desktop view's state is asked (a subprocess)
MIN_SIZE = (200, 150)          # smaller managed windows (a page's dialog) are left where their app put them
CLIENT_MASK = 0x1FFFFF         # the part of a window's id its program chose; the rest names its connection (X.Org's own)
FOLLOW_EVERY = 1.0             # how often the Agent 屏幕 window's size is looked at (subprocesses on the desktop)
PANEL_TITLE = "Agent 屏幕 · 侧栏"      # side_panel.py's window
CURTAIN_TITLE = "Agent 屏幕 · 幕布"    # the window of ours that covers the cards not on the stage
PANEL_WAIT = 10                # a side panel started this recently is waited for before the cards are laid out
ASKED_FRESH = 120              # an agent's request to show its window is acted on this long after it was written
REOPEN_AFTER = 600             # after the user closes the view, new agent windows do not reopen it for this long
STARTING = 20                  # a view opened this recently counts as open while its window comes up
RETRY_FIRST, RETRY_MOST = 30.0, 300.0   # a view that did not come up is opened again this much later, doubling
UNSEEN_EVERY = 15.0            # how often unseen.json is written again while agent windows are in nobody's sight
NOBODYS = 1.0                  # a window of the agents' Chrome that nobody tagged may be the user's this long after it came
BAR_PREFIX = "控制 · "
# What a window is (the class half of WM_CLASS): a page can give itself any title, also one of ours, but not this. The
# last of the bars is capkit's own, which it shows where this one is not installed.
BAR_CLASSES = ("OpenCodeControlBar", "Control_bar.py")
PANEL_CLASS = "OpenCodeSidePanel"
CURTAIN_CLASS = ("opencode-curtain", "OpenCodeCurtain")
NESTED_CLASS = "Xephyr"                 # a program's own screen
# Control directories a tagged window may name: its server's own state (agent Chrome leases, sandboxes). A tag
# naming anything else gets no bar: the bar writes control.json there.
CONTROL_ROOTS = (Path.home() / ".local/state/opencode-browser-agent/control", Path("/tmp"))
PANEL_CARD = re.compile(r"panel-[0-9a-f]{8}")      # a window the user opened in OpenCode's side panel (cards.py)
SHIELDED = ("agent", "paused", "unknown")   # who-operates states in which the user's input is kept off the window
SANDBOX = re.compile(r"sbx_[0-9a-f]{8}")
BAND = 2_000_000               # pixels read from the X server in one request (read_pixels)
STRIP = 125_000                # pixels of one request when a kept picture is read again strip by strip (read_into). 2026-12-22,
                               # a 3708x2096 window on Xvfb: 16.9 ms (60,000: 23.6, 250,000: 21.5, 2,000,000: 34.6; read_pixels
                               # and one picture made of it: 39.5)
REDUCING_GAP = 1.1             # shrunk(): what is left to LANCZOS after whole pixels were averaged, at least (PIL's word)
BACKDROP = 0x141821            # the backdrop's plain colour
BACKDROP_MARK = "#343c4d"      # the empty stage's symbol: quiet, a step above the background
BACKDROP_GLYPH = 120           # its size at interface scale 100%


def run(args, env, timeout=5):
    try:
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


class Win:
    """A managed window: its title and its frame (the window plus the decoration the window manager adds); card and
    control are its _OPENCODE_CARD / _OPENCODE_CONTROL_DIR tags, when its server set them; replaces: the window it takes
    over from (_OPENCODE_REPLACES: a mirror host of a new release, mirror_host.py --replaces)."""
    __slots__ = ("wid", "title", "x", "y", "w", "h", "extents", "card", "control", "transient", "fixed", "above",
                 "leader", "startup", "state", "frame", "kind", "replaces")

    def __init__(self, wid, title, x, y, w, h, extents, card=None, control=None, transient=False, fixed=False,
                 above=False, leader=None, startup=None, state=(), frame=None, kind=None, replaces=None):
        self.wid, self.title, self.extents, self.card, self.control = wid, title, extents, card, control
        self.replaces = replaces
        self.transient, self.fixed = transient, fixed
        self.frame = frame                           # the window manager's window around it: each window has its own
        self.kind = kind                             # the class half of its WM_CLASS; None: not looked at
        self.startup, self.state = startup, state    # what started it (_NET_STARTUP_ID); "maximized", "fullscreen", "modal"
        self.above, self.leader = above, leader     # in the upper layer (_NET_WM_STATE_ABOVE); the window it is transient for
        left, right, top, bottom = extents
        self.x, self.y, self.w, self.h = x - left, y - top, w + left + right, h + top + bottom

    def __repr__(self):
        return f"Win({hex(self.wid)}, {self.title!r}, {self.x},{self.y} {self.w}x{self.h})"


def panel_of(win, windows=None):
    """The card id of a window the user opened in OpenCode's side panel (cards.py), or None: its tag, or before it is
    tagged the startup id it was opened with (Chrome) or the title given to it (a program's own screen). With the other
    windows also that of a dialog: the card its window belongs to."""
    if ours(win):
        return None                     # its bar carries the same tag
    if win.card and PANEL_CARD.fullmatch(win.card):
        return win.card
    found = PANEL_CARD.search(win.startup or "")
    if not found and win.kind in (None, NESTED_CLASS):          # any page may call itself that
        found = re.search(r" · (panel-[0-9a-f]{8})$", win.title)
    if found:
        return found.group(found.lastindex or 0)
    leader, seen = win.leader, {win.wid}
    while windows and leader in windows and leader not in seen:
        seen.add(leader)
        own = panel_of(windows[leader])
        if own:
            return own
        leader = windows[leader].leader
    return None


def told_title(win):
    """A window's title as it is recorded: of one the user opened in OpenCode's side panel, only which card it is."""
    own = panel_of(win)
    return f"panel:{own}" if own else win.title


def is_bar(win):
    """A control bar: ours by what it is, and called after the window it belongs to."""
    return win.title.startswith(BAR_PREFIX) and win.kind in (None, *BAR_CLASSES)


def is_panel(win):
    return win.title == PANEL_TITLE and win.kind in (None, PANEL_CLASS)


def is_curtain(win):
    return win.title == CURTAIN_TITLE and win.kind in (None, CURTAIN_CLASS[1])


def ours(win):
    """A window of this service's own: a control bar, the side panel or the curtain."""
    return is_bar(win) or is_panel(win) or is_curtain(win)


def owner_of(title):
    """Whose a window is, as the screen journal names it: sbx_<id> / capkit:<title> / panel:<card> / window:<title>."""
    found = SANDBOX.search(title)
    if found:
        return found.group(0)
    if title.startswith("panel:"):
        return title
    if re.search(r" \[\d+x\d+ @[\d.]+x\]$", title):
        return "capkit:" + re.sub(r" \[\d+x\d+ @[\d.]+x\]$", "", title)
    return "window:" + title


def pair(windows):
    """{window id: bar id}: a bar and a window tagged with the same card id, else every bar "控制 · T" whose window
    "T" (or capkit's "T [WxH @Sx]") is on the screen; a window the user opened in OpenCode's side panel is never found
    by its title, which a page gives itself."""
    bars = sorted((w for w in windows.values() if is_bar(w)), key=lambda w: w.wid)
    others = sorted((w for w in windows.values() if not is_bar(w)), key=lambda w: w.wid)
    pairs = {}
    for bar in bars:
        target = bar.title[len(BAR_PREFIX):]
        for win in others:
            if win.wid not in pairs and (win.card == bar.card if bar.card else not panel_of(win) and
                                         (win.title == target or win.title.startswith(target + " ["))):
                pairs[win.wid] = bar.wid
                break
    return pairs


def panel_cards_dir():
    """Where the windows the user opened in OpenCode's side panel keep their control directories (cards.py)."""
    return Path(screen_settings.PATH).with_name("cards")


def small(win):
    return win.w < MIN_SIZE[0] or win.h < MIN_SIZE[1]


def chain_top(wid, windows):
    """The window at the top of a window's chain of leaders (WM_TRANSIENT_FOR): itself when it names none that is there."""
    seen = {wid}
    while True:
        leader = windows[wid].leader
        if not leader or leader not in windows or leader in seen:
            return wid
        seen.add(leader)
        wid = leader


def membership(windows, pairs, mask=CLIENT_MASK):
    """(the windows that are cards {window: Win}, the small windows that join one {window: its card's window}): every
    managed window that is not ours, no dialog of a card and not too small, is a card. A window that takes over from another
    (a mirror host of a new release) is not one while that other is there: the card is one window until the other goes, and
    then the new one in the same look (mirror_relaunch.py).

    Nothing an agent's program shows stays out of every card (2026-12-03, the audit: `zenity --question`, an askpass
    prompt and a Qt program whose main window is a dialog waited on a window in no tab):
      - a dialog (transient) whose chain of leaders reaches a card is in that card's picture (cards.give_extras) and no
        card; one whose chain reaches none (it names no window, or one that is not there: a program's unmapped leader
        window) is a card of its own;
      - a small window that is no dialog joins the card of its X client when that has exactly one, and is a card when
        the client has none (or several: nothing says which it belongs to). A dialog of a small window that joined a card
        is in that card's picture with it.
    Such a card keeps its own size on the stage (Screens.place).

    One calculation for the tiler and the feed, for what is a card and for what joins one (Codex on
    wjxssb/opencode-setup#76: counted once for the cards and again, over the cards found, for the joining, a toolbox
    whose dialog opened was no card and in no card's picture). A program's cards are counted before any small window
    or its dialogs: its main windows and the dialogs that stand alone."""
    bars = set(pairs.values())
    mine = {wid: w for wid, w in windows.items() if wid not in bars and not ours(w) and not (w.replaces and w.replaces in windows)}
    cards = {wid: w for wid, w in mine.items() if not w.transient and not small(w)}
    tops = {wid: chain_top(wid, windows) for wid, w in mine.items() if w.transient}
    cards.update((wid, mine[wid]) for wid, top in tops.items() if top == wid)        # dialogs that stand alone
    clients = {}
    for wid in cards:
        clients.setdefault(wid & ~mask, []).append(wid)
    joined = {}
    for wid, w in mine.items():
        if not w.transient and small(w):
            same = clients.get(wid & ~mask, ())
            if len(same) == 1:
                joined[wid] = same[0]
            else:
                cards[wid] = w
    # a dialog whose chain reaches neither a card, a window in a card's picture nor one of ours (dialogs that name each
    # other) is a card: the first of them, the others are its dialogs
    for wid in tops:
        at, seen = wid, {wid}
        while wid not in cards:
            leader = windows[at].leader
            if not leader or leader not in windows or leader in seen:
                cards[wid] = mine[wid]
            elif leader in cards or leader in joined or leader not in mine:
                break
            else:
                seen.add(leader)
                at = leader
    return {wid: w for wid, w in mine.items() if wid in cards}, joined


def cards_of(windows, pairs, mask=CLIENT_MASK):
    """The windows that are cards (membership)."""
    return membership(windows, pairs, mask)[0]


def joins(wid, windows, apps, mask=CLIENT_MASK, pairs=None):
    """The card a small window that is no dialog joins: the one card of its X client (membership), or None; None too when
    that card is not among `apps` (one that is being closed)."""
    card = membership(windows, pair(windows) if pairs is None else pairs, mask)[1].get(wid)
    return card if card in apps else None


def replacements(windows):
    """{replaced window: the window that takes over from it}, as the windows' _OPENCODE_REPLACES tags say now. Only while a
    tag stands: the new host drops it a few seconds after it took over (the tiler has made the swap by then), and an id
    the X server gives to a later window must never be taken for the replaced one (Codex on pull request 63)."""
    return {w.replaces: wid for wid, w in windows.items() if w.replaces}


def allowed_control_dir(value):
    """A tagged window's control directory, when it is one a bar may write to (an absolute existing directory under
    CONTROL_ROOTS, owned by this user); else None."""
    if not value or not os.path.isabs(value):
        return None
    try:
        path = Path(value).resolve(strict=True)
        st = path.stat()
    except (OSError, RuntimeError):
        return None
    if not path.is_dir() or st.st_uid != os.getuid():
        return None
    for root in (*CONTROL_ROOTS, panel_cards_dir()):
        try:
            path.relative_to(root.resolve() if root.exists() else root)
        except ValueError:
            continue
        return path
    return None


def open_display(name, auth):
    """An Xlib connection to the private screen (with its own Xauthority) and the atoms used here."""
    from Xlib import display
    if not auth:
        d = display.Display(name)
    else:
        with OPENING:                   # the Xauthority is looked up in the process's environment: one at a time
            saved = os.environ.get("XAUTHORITY")
            os.environ["XAUTHORITY"] = auth
            try:
                d = display.Display(name)
            finally:
                if saved is None:
                    os.environ.pop("XAUTHORITY", None)
                else:
                    os.environ["XAUTHORITY"] = saved
    return d, atoms_of(d)


def atoms_of(d):
    """The names used here, as this X server numbers them."""
    return {atom: d.intern_atom(atom) for atom in (
        "_NET_CLIENT_LIST", "_NET_WM_NAME", "UTF8_STRING", "_NET_FRAME_EXTENTS", "_MOTIF_WM_HINTS", "_NET_WM_PID",
        "_OPENCODE_CARD", "_OPENCODE_CONTROL_DIR", "_NET_WM_WINDOW_TYPE", "_NET_WM_WINDOW_TYPE_DIALOG",
        "_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_STATE", "_NET_WM_STATE_ABOVE", "_NET_WM_STATE_MODAL", "_NET_RESTACK_WINDOW", "_NET_CLOSE_WINDOW",
        "_NET_CLIENT_LIST_STACKING", "_NET_STARTUP_ID", "_NET_WM_STATE_FULLSCREEN", "_NET_WM_STATE_MAXIMIZED_VERT",
        "_NET_WM_STATE_MAXIMIZED_HORZ", "_OPENCODE_REPLACES")}


def read_pixels(drawable, x, y, width, height):
    """A rectangle of a window or the screen as BGRX bytes, asked for in bands of at most BAND pixels: python-xlib
    takes far longer for one large answer than for several small ones (2026-11-10: 393 ms for 3840x2160 in one
    request, 12 ms for 1920x1080; a 4K agent screen was shown in the terminal a second late)."""
    from Xlib import X
    rows = max(1, BAND // max(1, width))
    return b"".join(drawable.get_image(x, top, width, min(rows, y + height - top), X.ZPixmap, 0xFFFFFFFF).data
                    for top in range(y, y + height, rows))


def read_into(image, drawable, x, y, width, height):
    """A rectangle of a window read again into IMAGE, the picture kept of all of it (RGB, at (0, 0) of the window): strip
    by strip, so that no copy of the whole is made beside it (read_pixels joins all of it, and a picture made of that is
    one more), each strip small enough for python-xlib to take quickly (STRIP)."""
    from PIL import Image
    from Xlib import X
    rows = max(1, STRIP // max(1, width))
    for top in range(y, y + height, rows):
        high = min(rows, y + height - top)
        raw = drawable.get_image(x, top, width, high, X.ZPixmap, 0xFFFFFFFF).data
        if len(raw) != width * high * 4:
            raise ValueError("short")
        image.paste(Image.frombytes("RGB", (width, high), raw, "raw", "BGRX"), (x, top))


def shrunk(image, size, part=None):
    """IMAGE made SIZE for the card, or only PART (x0, y0, x1, y1) of that smaller picture: the same pixels whether it is
    asked for whole or in parts, so that a part drawn alone fits what stands around it. Whole pixels are averaged first
    (Image.reduce, on blocks that lie the same for a part as for the whole) and LANCZOS does the rest, as PIL's
    resize(reducing_gap=) does for a whole picture. 2026-12-22, 3708x2096 to 1600x904: 32 ms (LANCZOS alone: 73 ms), 1.7 of
    255 away from it on average on text and thin lines, and not told apart by eye."""
    import math
    from PIL import Image
    w, h = size
    full_w, full_h = image.size
    x0, y0, x1, y1 = part or (0, 0, w, h)
    fx, fy = full_w / w, full_h / h                                    # pixels of the window to one of the card
    bx, by = max(1, int(fx / REDUCING_GAP)), max(1, int(fy / REDUCING_GAP))    # of which so many are averaged first
    # The blocks the part is made of: its own and those LANCZOS reaches from its edges (3 pixels of the result, and one
    # block more for where its edge is rounded to)
    mx, my = math.ceil(3 * fx / bx) + 1, math.ceil(3 * fy / by) + 1
    a0, a1 = max(0, math.floor(x0 * fx / bx) - mx), min(math.ceil(full_w / bx), math.ceil(x1 * fx / bx) + mx)
    b0, b1 = max(0, math.floor(y0 * fy / by) - my), min(math.ceil(full_h / by), math.ceil(y1 * fy / by) + my)
    box = (a0 * bx, b0 * by, min(full_w, a1 * bx), min(full_h, b1 * by))
    small = image.crop(box) if (bx, by) == (1, 1) else image.reduce((bx, by), box=box)
    # (kept inside the picture: the last bit of a division may put an edge a hair outside it)
    return small.resize((x1 - x0, y1 - y0), Image.LANCZOS,
                        box=(max(0.0, x0 * fx / bx - a0), max(0.0, y0 * fy / by - b0),
                             min(float(small.size[0]), x1 * fx / bx - a0), min(float(small.size[1]), y1 * fy / by - b0)))


def trim_memory():
    """What this process freed goes back to the system: glibc keeps freed blocks in its heap (up to 32 MiB each, once
    blocks that large were used), and a window's pictures are that large. 2026-12-22: two mirror hosts of 3708x2096
    windows held 760 MiB of heap each after five hours, 520 of it swapped out; the lab (ops/heap) reached 140 MiB in ten
    minutes and never the 760, so what made it grow that far is not known. Measured there: a host that stands still
    keeps 5 MiB of heap with this, 70 to 130 without. For a host to call when its picture stands still: it costs under
    a millisecond, and what is given back is asked for again with the next picture. Never raises."""
    try:
        import ctypes
        ctypes.CDLL(None).malloc_trim(0)
    except Exception:  # noqa: BLE001 - another C library: nothing to give back this way
        pass


def size_of(view):
    """The client size a card's view.json asks for, or None."""
    size = view.get("size")
    if isinstance(size, dict) and isinstance(size.get("width"), int) and isinstance(size.get("height"), int):
        return size["width"], size["height"]
    return None


def read_view(directory):
    try:
        value = json.loads((directory / "view.json").read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def fill(at, length, low, room):
    """Where a window of this length begins on one axis: at the far end of the room when it is shorter; when it is
    longer, where it is, as long as it leaves nothing of the room empty."""
    return low + room - length if length <= room else min(low, max(low + room - length, at))


def text_property(w, atom):
    """A UTF-8 text property of a window, or None."""
    from Xlib import X
    try:
        prop = w.get_full_property(atom, X.AnyPropertyType)
    except Exception:  # noqa: BLE001 - the window closed
        return None
    if not prop or not prop.value:
        return None
    raw = prop.value
    raw = raw.encode("latin-1", "replace") if isinstance(raw, str) else bytes(raw)
    return raw.decode("utf-8", "replace").strip("\0") or None


def unsure_property(w, atom):
    """A missing marker is clear; a read failure is not evidence that the window is safe to record."""
    from Xlib import X
    try:
        return w.get_full_property(atom, X.AnyPropertyType) is not None
    except Exception:  # noqa: BLE001 - the window may have gone or its property may be unavailable
        return True


def read_windows(d, atoms, kept=None):
    """Managed windows on a screen: id -> Win. Not filtered by WM_CLASS: Chrome takes its class from whoever
    launched it. `kept`: what never changes of a window while it is there ({window: (its frame, its class, its startup
    id)}), for whoever looks again and again."""
    from Xlib import X, Xatom, Xutil
    root = d.screen().root
    listed = root.get_full_property(atoms["_NET_CLIENT_LIST"], X.AnyPropertyType)
    found = {}
    known = kept if kept is not None else {}
    for wid in (listed.value if listed else []):
        try:
            w = d.create_resource_object("window", wid)
            frame = w.query_tree().parent.id            # the X server gives a window's id to a later one: not its frame
            if known.get(wid, (None,))[0] != frame or not known[wid][1]:
                known[wid] = (frame, (w.get_wm_class() or ("", ""))[1],
                              text_property(w, atoms["_NET_STARTUP_ID"]) if "_NET_STARTUP_ID" in atoms else None)
            elif known[wid][2] is None and "_NET_STARTUP_ID" in atoms:
                # A toolkit may set this after WM_CLASS and mapping; absence is not a stable property.
                startup = text_property(w, atoms["_NET_STARTUP_ID"])
                if startup is not None:
                    known[wid] = (frame, known[wid][1], startup)
            name = w.get_full_property(atoms["_NET_WM_NAME"], atoms["UTF8_STRING"])
            if not name:
                # Xephyr sets only WM_NAME, as type STRING but holding UTF-8 bytes ("·", Chinese titles).
                name = w.get_full_property(Xatom.WM_NAME, X.AnyPropertyType)
            raw = name.value if name else b""
            raw = raw.encode("latin-1", "replace") if isinstance(raw, str) else bytes(raw)
            try:
                title = raw.decode("utf-8")
            except UnicodeDecodeError:
                title = raw.decode("latin-1")
            g = w.get_geometry()
            at = w.translate_coords(root, 0, 0)
            ext = w.get_full_property(atoms["_NET_FRAME_EXTENTS"], X.AnyPropertyType)
            extents = tuple(int(v) for v in ext.value[:4]) if ext and len(ext.value) >= 4 else (0, 0, 0, 0)
            kind = w.get_full_property(atoms["_NET_WM_WINDOW_TYPE"], X.AnyPropertyType) \
                if "_NET_WM_WINDOW_TYPE" in atoms else None
            leader = w.get_wm_transient_for()
            transient = bool(leader) or bool(kind and atoms.get("_NET_WM_WINDOW_TYPE_DIALOG") in list(kind.value))
            state = w.get_full_property(atoms["_NET_WM_STATE"], X.AnyPropertyType) if "_NET_WM_STATE" in atoms else None
            states = list(state.value) if state else []
            above = atoms.get("_NET_WM_STATE_ABOVE") in states
            told = tuple(name for name, atom in (("fullscreen", "_NET_WM_STATE_FULLSCREEN"), ("modal", "_NET_WM_STATE_MODAL"),
                                                 ("maximized", "_NET_WM_STATE_MAXIMIZED_VERT"),
                                                 ("maximized", "_NET_WM_STATE_MAXIMIZED_HORZ")) if atoms.get(atom) in states)
            # A window that only has one size (an Xephyr screen started without -resizeable: a GUI sandbox) keeps it
            hints = w.get_wm_normal_hints()
            fixed = bool(hints and hints.flags & Xutil.PMinSize and hints.flags & Xutil.PMaxSize and hints.min_width > 0
                         and (hints.min_width, hints.min_height) == (hints.max_width, hints.max_height))
            replacing = w.get_full_property(atoms["_OPENCODE_REPLACES"], Xatom.CARDINAL) if "_OPENCODE_REPLACES" in atoms else None
            found[int(wid)] = Win(int(wid), title, -at.x, -at.y, g.width, g.height, extents,
                                  text_property(w, atoms["_OPENCODE_CARD"]) if "_OPENCODE_CARD" in atoms else None,
                                  text_property(w, atoms["_OPENCODE_CONTROL_DIR"]) if "_OPENCODE_CONTROL_DIR" in atoms
                                  else None, transient, fixed, above, leader.id if leader else None,
                                  known[wid][2], told, frame, known[wid][1],
                                  int(replacing.value[0]) if replacing and len(replacing.value) else None)
        except Exception:  # noqa: BLE001 - the window closed while it was read
            continue
    for wid in [wid for wid in known if wid not in found]:
        del known[wid]
    return found


def window_pid(d, atoms, wid):
    from Xlib import X
    try:
        pid = d.create_resource_object("window", wid).get_full_property(atoms["_NET_WM_PID"], X.AnyPropertyType)
    except Exception:  # noqa: BLE001 - gone
        return None
    return pid.value[0] if pid and len(pid.value) else None


def client_pid(d, wid):
    """The process a window's X connection belongs to (X-Resource), for a window without _NET_WM_PID; None without it."""
    try:
        d.res_query_version()
        answer = d.res_query_client_ids([{"client": wid, "mask": 2}])
        return next((int(entry.value[0]) for entry in answer.ids if len(entry.value)), None)
    except Exception:  # noqa: BLE001 - no X-Resource, or the window went away
        return None


def session_of(pid):
    """The session directory a control bar process was started for (its --session argument: capkit's CLI)."""
    try:
        argv = Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
    except (OSError, ValueError, TypeError):
        return None
    return Path(argv[argv.index("--session") + 1]) if "--session" in argv[:-1] else None


def sandbox_folder(title):
    """The session directory of a sandbox whose control bar is not up yet: by the id its window's title ends with (what the agent called it may
    name another one)."""
    found = SANDBOX.findall(title or "")
    return next(iter(Path(tempfile.gettempdir()).glob(f"visual-sandbox-{found[-1]}-*")), None) if found else None


def control_state(session):
    try:
        state = json.loads((session / "control.json").read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def asks_for_help(state, now):
    """The agent handed this window to the user with a request (sandbox_control mode human, by agent), recently."""
    return state.get("mode") == "human" and state.get("by") == "agent" and \
        isinstance(state.get("ts"), (int, float)) and now - state["ts"] < 120


class Screens:
    def __init__(self, private, private_auth, desktop_env, run_dir, view, log):
        self.private = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": private,
                        **({"XAUTHORITY": private_auth} if private_auth else {})}
        self.private_auth = private_auth
        self.desktop = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **desktop_env}
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir, 0o700)
        self.view = view
        # The view script must show this private screen (not its default) and keep its state where --status looks.
        self.view_env = {**self.desktop, "OPENCODE_AGENT_DISPLAY": private, "OPENCODE_AGENT_XAUTHORITY": private_auth or "",
                         "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
                         "HOME": os.environ.get("HOME") or str(Path.home()),
                         **{k: os.environ[k] for k in ("OPENCODE_AGENT_SCREEN_SETTINGS",) if os.environ.get(k)}}
        self.log = log
        self.known = set()          # agent windows already seen
        self.shown_in_view = set()  # what the desktop view was showing when the user closed it
        self.in_panel_told = frozenset()          # the last new windows left to the side panel (told once)
        self.waiting = panel_watchers.Waiting()  # agent windows left to a side panel, looked at again on every pass
        self.started_by = started_by.Cache()     # whose command opened a window: is its session's panel there
        self.came, self.young = {}, set()   # window -> when it was first seen; those that may still turn out the user's
        self.panel_seen = set()     # windows the user opened in OpenCode's side panel, already seen
        self.decor = {}             # window id -> decorated (as last set here)
        self.was_open = False
        self.closed_at = 0.0
        self.opened_at = 0.0
        self.failed_starts, self.retry_at = 0, 0.0     # views that did not come up in a row; when the next is tried
        self.unseen_told, self.unseen_at = None, 0.0   # what unseen.json says (sessions with windows nobody sees), and when
        self.notify_show = threading.Event()           # set when the user clicks "打开 Agent 屏幕" on a desktop notice
        self.x = None               # Xlib connection to the private screen
        self.mask = CLIENT_MASK     # which part of a window's id its program chose (the screen's own, once connected)
        self.backdrop = None
        self.frames = {}            # window -> the frame it had at the last look
        self.looked = {}            # ... -> what never changes of it (read_windows)
        self.unsettled = 0          # passes in a row that ended before everything had its place
        self.sessions = {}          # control bar window -> (its process, the session directory it was started for)
        self.helped = {}            # agent window -> the help request (its control ts) already shown to the user
        self.spawned = {}           # card id -> {"proc", "seen"}: bars started here for tagged windows
        self.moving = None
        self.shields = {}           # agent window -> {"win", "box"}: the input-only cover while the agent holds it
        self.held = {}              # agent window -> its last who-operates mode (focus moves on a change)
        self.view_checked, self.view_was = 0.0, False
        self.view_confirmed = False    # view_was is what a status check said (not what opening the view takes for granted)
        self.followed_at, self.pending_size = 0.0, None    # the Agent 屏幕 window's size, once it held for two looks
        self.size_seen = None       # the screen's size at the last look (a change not made here is journaled too)
        self.settings_seen = None   # the screen settings (seq) last journaled
        self.panel, self.panel_at = None, 0.0   # the side panel process started here, and when
        self.left = 0               # the side panel's width: where the stage begins
        self.cover = None           # the curtain: an X window of this connection
        self.stage = stage.read_state()          # what is on the stage (stage.json keeps it across restarts)
        self.order = [card["wid"] for card in self.stage["cards"]]   # the cards in the order they appeared
        self.cards_seen = None      # the cards at the last look (None before the first: none of them is new then)
        self.staged = []            # windows that were on the stage, latest last
        self.replacing = {}         # window -> the window of a new release's mirror host that takes over from it
        self.asked = set()          # (window, what, ts): help requests already answered with the stage
        self.wants = {}             # window -> whether its view.json asked for it to be shown, at the last look
        self.titles = {}            # window -> its title at the last look (a window that closed still has a name)
        self.refocus = False        # the stage went to a window the agent holds: the keyboard goes to its shield
        self.published = None       # stage.json as last written
        self.arranged = None        # the last arrangement told in events.jsonl
        self.too_large = set()      # one-size windows already told to be larger than the stage
        self.journal = None
        self.bar_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": private,
                        "HOME": os.environ.get("HOME") or str(Path.home()), "GDK_BACKEND": "x11", "NO_AT_BRIDGE": "1",
                        "GSETTINGS_BACKEND": "memory", "XDG_RUNTIME_DIR": str(self.run_dir),
                        **({"XAUTHORITY": private_auth} if private_auth else {}),
                        **{k: os.environ[k] for k in ("OPENCODE_AGENT_SCREEN_SETTINGS", "OPENCODE_AGENT_PANEL_LAYOUT")
                           if os.environ.get(k)}}
        runtime = self.view_env["XDG_RUNTIME_DIR"]
        self.notify_env = {**self.desktop, "DBUS_SESSION_BUS_ADDRESS": os.environ.get(
            "DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus", "XDG_RUNTIME_DIR": runtime}
        # The state, not the exit code: a manager that cannot be reached also exits 1, like a degraded one (user_scopes).
        self.scoped = user_scopes.usable(self.view_env)

    # ---- the private screen -------------------------------------------------------------------------------------
    def connect(self):
        if self.x is None:
            self.x, self.atoms = open_display(self.private["DISPLAY"], self.private_auth)
            self.mask = self.x.display.info.resource_id_mask
            try:
                # Every window is drawn off-screen and the server puts what is visible on the screen: a window under
                # the curtain stays whole (the side panel's pictures, the journal) and Chrome keeps rendering it.
                # Held as long as this connection; the recorder and the side panel ask for it too.
                from Xlib.ext import composite
                self.x.composite_query_version()
                self.x.screen().root.composite_redirect_subwindows(composite.RedirectAutomatic)
                self.x.sync()
            except Exception as error:  # noqa: BLE001 - covered windows are then not drawn; the layout still works
                self.event("composite_unavailable", error=f"{type(error).__name__}: {error}"[:200])
        return self.x

    def ask_wm(self, wid, request, *data):
        """An EWMH request to the window manager about a window (a client message to the root window)."""
        from Xlib import X, protocol
        d = self.connect()
        message = protocol.event.ClientMessage(window=wid, client_type=self.atoms[request],
                                               data=(32, (list(data) + [0] * 5)[:5]))
        d.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)

    def card_state(self, bar):
        """Who operates a card: the control.json of the session its bar process was started for."""
        session = self.card_dir(bar)
        return control_state(session) if session else {}

    def card_dir(self, bar):
        pid = window_pid(self.connect(), self.atoms, bar)
        known = self.sessions.get(bar)
        if known is None or known[0] != pid or known[1] is None:
            known = self.sessions[bar] = (pid, session_of(pid))
        return known[1]

    def forget_reused(self, windows):
        """The X server gives the id of a window that closed to a later one (a page opened after another was closed has
        its id, and its bar the other's): nothing that was known of the one holds for the other."""
        for wid, win in windows.items():
            if self.frames.get(wid, win.frame) == win.frame:
                continue
            for known in (self.decor, self.sessions, self.helped, self.held, self.wants, self.titles):
                known.pop(wid, None)
            for known in (self.known, self.panel_seen, self.too_large):
                known.discard(wid)
            self.asked = {entry for entry in self.asked if entry[0] != wid}
            self.waiting.forget(wid)
            if wid in self.shields:
                self.drop_shield(wid)
        self.frames = {wid: win.frame for wid, win in windows.items()}

    def card_file(self, bar, name):
        session = self.card_dir(bar)
        if not session:
            return {}
        try:
            value = json.loads((session / name).read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    # ---- bars for tagged windows ---------------------------------------------------------------------------------
    def start_bars(self, windows, pairs):
        """A window its server tagged (_OPENCODE_CARD + _OPENCODE_CONTROL_DIR) and that has no bar gets one, started
        here with that directory; a bar started here is stopped once its window has been gone for 10 s."""
        now = time.time()
        barred = {w.card for w in windows.values() if is_bar(w) and w.card}
        live = set()
        for wid, win in windows.items():
            if not win.card or is_bar(win):
                continue
            live.add(win.card)
            if wid in pairs or win.card in barred or not win.control:
                continue
            started = self.spawned.get(win.card)
            if started and started.get("proc") is not None and started["proc"].poll() is None:
                continue            # its window is coming up
            directory = allowed_control_dir(win.control)
            if directory is None:
                if not (started and started.get("refused")):
                    self.event("bar_refused", card=win.card, control=win.control)
                    self.spawned[win.card] = {"proc": None, "seen": now, "refused": True}
                continue
            try:
                card = json.loads((directory / "card.json").read_text())
            except (OSError, ValueError):
                card = {}
            card = card if isinstance(card, dict) else {}
            if card.get("bar") is False:
                # 「整个桌面」 (desktop_card.py): the user's own and only theirs; no bar, so nobody hands it to an agent
                continue
            label = card.get("title") if isinstance(card.get("title"), str) else win.title
            # (a title may begin with dashes, or be one of the bar's own options)
            argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("control_bar.py")),
                    "--session", str(directory), f"--title={label[:80]}", f"--card={win.card}"]
            try:
                proc = subprocess.Popen(argv, env=self.bar_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as error:
                self.event("bar_failed", card=win.card, error=str(error))
                continue
            self.spawned[win.card] = {"proc": proc, "seen": now}
            # what the user has open in OpenCode's side panel is theirs: which page it is (its host) is not recorded
            self.event("bar_started", card=win.card, **({} if panel_of(win) else {"title": label}))
        for card, started in list(self.spawned.items()):
            if card in live:
                started["seen"] = now
            elif now - started["seen"] > 10:
                proc = started.get("proc")
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                del self.spawned[card]

    # ---- the shield: the user's input stays off a window the agent holds -----------------------------------------
    def frame_of(self, wid):
        """The window manager's frame of a client window (the root's child that holds it)."""
        d = self.connect()
        root = d.screen().root.id
        w = d.create_resource_object("window", wid)
        for _ in range(8):
            parent = w.query_tree().parent
            if not parent or parent.id in (0, root):
                return w
            w = parent
        return w

    def drop_shield(self, wid):
        # Destroying a frame destroys all its children, even on another
        # connection. A late DestroyWindow returns BadWindow asynchronously.
        from Xlib import error
        self.shields.pop(wid)["win"].destroy(onerror=error.CatchError(error.BadWindow))

    def shield_box(self, wid, current):
        # The frame clips its children. Keep origin in frame coordinates even
        # during an asynchronous move. x=-32768 must always fully park a shield.
        width, height = self.screen
        tw, th = self.moving[1][2:] if self.moving and self.moving[0] == wid else (0, 0)
        return (0, 0, min(32767, max(current[2], width, tw)), min(32767, max(current[3], height, th)))

    def shield(self, windows, pairs):
        """Cover the card on the stage, while the agent holds it, with an input-only window (it draws nothing, so the
        view and the screen journal never see it); remove it when the user holds the card and give the window the
        keyboard. A click or key on a shield is a hint for the card's bar (hint.json): it points at 「我来操作」. The
        cards under the curtain need none: nothing of them can be clicked."""
        from Xlib import X, error
        d = self.connect()
        want = {}
        for wid, bar in pairs.items():
            if wid not in windows:
                continue
            state = self.card_state(bar)
            mode = state.get("mode", "agent") if state else "agent"
            mode = mode if mode in ("agent", "human", "paused") else "unknown"
            on_stage = wid == self.stage["selected"]
            if self.held.get(wid) not in (None, mode) and mode == "human" and on_stage:
                run(["wmctrl", "-ia", hex(wid)], self.private)        # the user's turn: typing goes to the window
            self.held[wid] = mode
            if mode in SHIELDED and on_stage:
                want[wid] = windows[wid]
        for wid in [w for w in self.shields if w not in want]:
            try:
                self.drop_shield(wid)
            except Exception:  # noqa: BLE001 - the connection was reset
                pass
        hand = stage.read_json(stage.hand_path()) if self.shields else {}
        gone = error.CatchError(error.BadWindow, error.BadMatch)            # the window closed meanwhile
        for wid, win in want.items():
            # windows[] precedes layout. Read the root child's actual geometry, including decorations.
            try:
                frame = self.frame_of(wid)
                g = frame.get_geometry()
            except (error.BadWindow, error.BadDrawable):
                # XGetGeometry reports BadDrawable when the WM removed its frame after query_tree.
                continue
            # An override-redirect sibling can slip *under* the client between
            # Openbox restacks. A frame child follows the frame atomically and is
            # clipped by it. Reserve the full screen for asynchronous growth.
            box = self.shield_box(wid, (g.x, g.y, g.width, g.height))
            entry = self.shields.get(wid)
            if entry and entry["frame"] != frame.id:
                self.drop_shield(wid)
                entry = None
            if entry is None:
                cover = frame.create_window(
                    *box, 0, 0, window_class=X.InputOnly, visual=X.CopyFromParent,
                    override_redirect=1, event_mask=X.ButtonPressMask | X.KeyPressMask, onerror=gone)
                cover.change_property(self.atoms["_NET_WM_NAME"], self.atoms["UTF8_STRING"], 8, b"opencode-shield", onerror=gone)
                cover.map(onerror=gone)
                entry = self.shields[wid] = {"win": cover, "box": box, "bar": pairs[wid], "frame": frame.id}
                try:                       # the keyboard leaves the window the agent now holds
                    focus = d.get_input_focus().focus
                    if getattr(focus, "id", None) == wid:
                        d.set_input_focus(cover, X.RevertToPointerRoot, X.CurrentTime, onerror=gone)
                except Exception:  # noqa: BLE001
                    pass
            elif entry["box"] != box:
                entry["win"].configure(width=box[2], height=box[3], onerror=gone)
                entry["box"] = box
            entry["bar"] = pairs[wid]
            if hand.get("wid") == wid and isinstance(hand.get("until"), (int, float)) and time.time() < hand["until"]:
                continue                   # an agent acts in it through the feed: its shield is aside for that
            try:
                entry["win"].configure(onerror=gone, x=0, y=0, stack_mode=X.Above)
                if self.refocus:           # the window that was on the stage may have had the keyboard
                    d.set_input_focus(entry["win"], X.RevertToPointerRoot, X.CurrentTime, onerror=gone)
            except Exception:  # noqa: BLE001 - restacked on the next pass
                pass
        self.refocus = False
        if self.moving:
            d.sync()    # wmctrl uses a different X connection; the cover must already be mapped
        else:
            d.flush()

    def hints(self):
        """Clicks and keys the shields caught since the last pass: tell each card's bar (hint.json)."""
        from Xlib import X
        d = self.connect()
        by_cover = {entry["win"].id: entry for entry in self.shields.values()}
        hinted = set()
        while d.pending_events():
            ev = d.next_event()
            if ev.type not in (X.ButtonPress, X.KeyPress):
                continue
            entry = by_cover.get(getattr(ev.window, "id", None))
            if not entry or entry["bar"] in hinted:
                continue
            hinted.add(entry["bar"])
            session = self.card_dir(entry["bar"])
            if session:
                try:
                    tmp = session / f"hint.json.{os.getpid()}.tmp"
                    tmp.write_text(json.dumps({"ts": time.time(), "what": "click" if ev.type == X.ButtonPress else "key"}))
                    os.replace(tmp, session / "hint.json")
                except OSError:
                    pass

    # ---- the stage: one window is shown, the others keep working under the curtain -------------------------------
    def wanted(self, pairs, apps, now):
        """[(window, by, reason)]: windows asked to be shown since the last look, each request once. An agent handed
        its window to the user with a request (control.json), or asked for its window to be shown (view.json
        "maximized" turning true: tier1's web_view main)."""
        found = []
        for wid, bar in pairs.items():
            if wid not in apps:
                continue
            control = self.card_state(bar)
            if asks_for_help(control, now) and (wid, "help", control["ts"]) not in self.asked:
                self.asked.add((wid, "help", control["ts"]))
                found.append((wid, "agent", f"the agent asks the user for a step: {control.get('reason') or '(no reason)'}"))
            view = self.card_file(bar, "view.json")
            wants, before = bool(view.get("maximized")), self.wants.get(wid)
            self.wants[wid] = wants
            fresh = isinstance(view.get("ts"), (int, float)) and now - view["ts"] < ASKED_FRESH
            if wants and fresh and not before:
                by = "user" if str(view.get("by", "")).startswith("human") else "agent"
                found.append((wid, by, f"asked for this window to be shown: {view.get('reason') or '(no reason)'}"))
        self.asked = {entry for entry in self.asked if entry[0] in apps}
        self.wants = {wid: wants for wid, wants in self.wants.items() if wid in apps}
        return found

    def choose(self, pairs, apps, now):
        """What the side panel asked for (stage.py: show a window, close one, whether new windows show by themselves)
        and which window is on the stage now (stage.decide); stage.json tells the panel."""
        # The stage chooser also has a first-window fallback: filtering only its "new" list still selects and publishes
        # an unclaimed popup, including its title, before the feed can establish whether it belongs to the user.
        apps = {wid: win for wid, win in apps.items() if wid not in self.young}
        state = self.stage
        previous = self.published or state
        recycled = {c["wid"] for c in previous.get("cards", []) if c["wid"] in apps
                    and "window_frame" in c and not stage.matches_window(c, c["wid"], apps[c["wid"]].frame)}
        if recycled:
            self.order = [w for w in self.order if w not in recycled]
            self.staged = [w for w in self.staged if w not in recycled]
            if self.cards_seen is not None:
                self.cards_seen.difference_update(recycled)
            if state["selected"] in recycled:
                state["selected"] = None
        for old, new in list(self.replacing.items()):
            # A card whose host a new release took over from (mirror_relaunch.py): the new window is the same card, in
            # the old one's place, on the stage when that one was.
            # Once: the tag stays a few seconds more and place() reads it again, but by then the old one is no longer in
            # the order (Codex on pull request 63: a second pass moved the card to the end and out of the stage history).
            if old not in apps and new in apps and (old in self.order or state["selected"] == old):
                del self.replacing[old]
                self.order = [new if wid == old else wid for wid in self.order if wid != new]
                self.staged = [new if wid == old else wid for wid in self.staged if wid != new]
                if self.cards_seen is not None:
                    self.cards_seen.add(new)
                if state["selected"] == old:
                    self.put_on_stage(new, "auto", "the same card: a new release's host took over from the one shown", pairs,
                                      apps, now)
        self.order = [wid for wid in self.order if wid in apps] + sorted(wid for wid in apps if wid not in self.order)
        picked, why, asked = None, None, []
        for request in stage.pending(state["handled"], now):
            state["handled"] = request["seq"]
            action, wid = request.get("action"), request.get("wid")
            if request["stale"]:
                continue
            if action in ("select", "close"):
                if type(wid) is not int or wid not in apps or not stage.matches_window(request, wid, apps[wid].frame):
                    continue
            if action == "select" and wid in apps:
                reason = str(request.get("reason"))[:200] if request.get("reason") else None
                if request.get("by") == "agent":         # an agent's wish: not away from a window the user operates
                    asked.append((wid, "agent", reason or "the agent acts in it"))
                else:
                    picked, why = wid, reason
            elif action == "close" and wid in apps:
                self.close(apps[wid], now, str(request.get("reason"))[:200] if request.get("reason") else None, pairs.get(wid))
            elif action == "follow_new" and isinstance(request.get("value"), bool) \
                    and request["value"] != state["follow_new"]:
                state["follow_new"] = request["value"]
                self.record("stage_setting", {"what": "follow_new", "from": not request["value"], "to": request["value"],
                                              "by": "user", "reason": "side panel", "ts": request["ts"]})
        new = [wid for wid in self.order if self.cards_seen is not None and wid not in self.cards_seen
               and wid not in self.young]
        own = {wid for wid in new if panel_of(apps[wid])}     # what the user opened in the panel shows there, not here
        self.cards_seen = set(apps) - self.young
        selected = state["selected"]
        held = selected in apps and selected in pairs and self.card_state(pairs[selected]).get("mode") == "human"
        if held and panel_of(apps[selected]):       # theirs for good: on the stage while they are at it
            held = stage.at_it(selected, now)
        choice = stage.decide(selected, self.order, picked, asked + self.wanted(pairs, apps, now),
                              [wid for wid in new if wid not in own], state["follow_new"], held, self.staged)
        if choice:
            if picked is not None and why and choice[0] == picked:
                choice = (picked, "user", why)
            self.put_on_stage(*choice, pairs, apps, now)
        elif new and held:
            run(["wmctrl", "-ia", hex(selected)], self.private)   # a new window takes the keyboard; the user is typing here
        self.titles = {wid: told_title(win) for wid, win in apps.items()}
        record = {**{key: state.get(key) for key in ("selected", "by", "reason", "ts", "follow_new", "handled")},
                  "cards": [{"wid": wid, "window_frame": apps[wid].frame, "title": apps[wid].title,
                             "session": str(self.card_dir(pairs[wid])) if wid in pairs and self.card_dir(pairs[wid])
                             else None} for wid in self.order]}
        if record != self.published:
            self.published = record
            try:
                stage.write_json(stage.state_path(), record)
            except OSError as error:
                self.event("stage_unwritable", error=str(error))

    def put_on_stage(self, wid, by, reason, pairs, apps, now):
        """Show this window (None: no window is left): journaled with who and why, and the keyboard follows: to the
        window when the user may type there, else away from the window that left the stage."""
        if wid in apps and not stage.still_managed(self.connect(), wid, apps[wid].frame):
            return
        before = self.stage["selected"]
        self.stage.update(selected=wid, by=by, reason=reason, ts=now)
        self.record("stage_changed", {"what": "stage", "from": self.titles.get(before),
                                      "to": told_title(apps[wid]) if wid in apps else None, "by": by, "reason": reason,
                                      "ts": now})
        if wid not in apps:
            return
        self.staged = [w for w in self.staged if w != wid and w in apps][-8:] + [wid]
        mode = self.card_state(pairs[wid]).get("mode", "agent") if wid in pairs else "human"
        if mode == "human":
            run(["wmctrl", "-ia", hex(wid)], self.private)
        else:
            self.refocus = True

    def close(self, win, now, reason=None, bar=None):
        """The user closed a window with × in the side panel (or its tab in OpenCode's): the window manager asks its
        app to close it (as its own close button would), and the journal says who did; so does the folder it is controlled by."""
        from Xlib import X
        if not stage.still_managed(self.connect(), win.wid, win.frame):
            return
        folder = self.card_dir(bar) if bar else sandbox_folder(win.title)
        if folder:
            stage.tell_closed(folder, reason or "× in the side panel", now)
        self.ask_wm(win.wid, "_NET_CLOSE_WINDOW", X.CurrentTime, 2)
        self.x.flush()
        own = panel_of(win)                # what a page of the user's is called is theirs
        self.record("window_close_requested", {"what": "window", "window": f"panel:{own}" if own else win.title,
                                               "wid": win.wid, "by": "user", "reason": reason or "× in the side panel",
                                               "ts": now})

    def curtain(self, area, wanted):
        """The curtain: a window of ours as large as the stage, in the upper layer below the window on the stage. It
        shows the screen's backdrop (paint_backdrop gives it the picture), so a window on the stage that is smaller
        than the stage has a quiet surround instead of the edges of the windows under it. Without cards there is
        none (the backdrop explains the screen)."""
        from Xlib import X, Xatom, Xutil
        d = self.connect()
        if not wanted:
            if self.cover is not None:
                self.cover.destroy()
                self.cover = None
            return
        if self.cover is None:
            self.cover = d.screen().root.create_window(
                area[0], area[1], area[2], area[3], 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent,
                background_pixel=BACKDROP)        # plain until paint_backdrop gives it the screen's picture
            self.cover.change_property(self.atoms["_NET_WM_NAME"], self.atoms["UTF8_STRING"], 8, CURTAIN_TITLE.encode())
            self.cover.set_wm_class(*CURTAIN_CLASS)
            # A dock: no title bar, never the keyboard, and the window manager keeps it in its upper layer
            self.cover.change_property(self.atoms["_NET_WM_WINDOW_TYPE"], Xatom.ATOM, 32,
                                       [self.atoms["_NET_WM_WINDOW_TYPE_DOCK"]])
            self.cover.set_wm_hints(flags=Xutil.InputHint, input=0)
            self.cover.set_wm_normal_hints(flags=Xutil.USPosition | Xutil.USSize)
            self.cover.map()
            self.cover_box = area
        elif self.cover_box != area:
            self.cover.configure(x=area[0], y=area[1], width=area[2], height=area[3])
            self.cover_box = area

    def layers(self, windows, pairs, apps):
        """The window on the stage and its bar are in the window manager's upper layer, above the curtain; every
        other card and bar is in the normal layer, under it: whatever raises one of them (a new window, tier1
        activating a page for a key) cannot bring it over the stage. A small window that names no owner (it is no
        card and is transient for nothing) stays visible above the stage, as it was above the tiles."""
        from Xlib import X
        shown = self.stage["selected"]
        joined = membership(windows, pairs, self.mask)[1]      # a small window is up with the card it is in the picture of
        up = {shown, pairs.get(shown)} | {wid for wid, win in windows.items()
                                          if wid not in self.young and wid not in apps and not ours(win) and not win.leader
                                          and (wid not in joined or joined[wid] == shown)}
        for wid, win in windows.items():
            if is_panel(win) or is_curtain(win):
                continue
            if win.above != (wid in up):
                self.ask_wm(wid, "_NET_WM_STATE", 1 if wid in up else 0, self.atoms["_NET_WM_STATE_ABOVE"], 0, 2)
        stacking = self.x.screen().root.get_full_property(self.atoms["_NET_CLIENT_LIST_STACKING"], X.AnyPropertyType)
        level = {int(wid): index for index, wid in enumerate(stacking.value)} if stacking else {}    # bottom to top
        cover = self.cover.id if self.cover is not None else None
        if cover in level and any(level.get(wid, len(level)) < level[cover] for wid in up if wid in windows
                                  and windows[wid].above):
            self.ask_wm(cover, "_NET_RESTACK_WINDOW", 2, 0, X.Below)        # the lowest of the upper layer
        bar = pairs.get(shown)
        if bar in level and shown in level and level[bar] < level[shown] and panel_of(windows[shown]):
            self.ask_wm(bar, "_NET_RESTACK_WINDOW", 2, 0, X.Above)          # a window larger than the stage runs under it
        panel = next((wid for wid, win in windows.items() if is_panel(win)), None)
        if panel in level and shown in level and level[panel] < level[shown]:
            self.ask_wm(panel, "_NET_RESTACK_WINDOW", 2, 0, X.Above)        # a window wider than the stage lies under it
        self.x.flush()

    def asked_size(self, bar):
        """The client size an agent or the user asked for this card's window (view.json "size": {"width", "height"}):
        the window takes it when the stage has room, else the stage."""
        return size_of(self.card_file(bar, "view.json")) if bar else None

    def ask_user(self, title, reason, view_is_open):
        """The agent handed a window to the user with a request: say so on the user's desktop. The Agent 屏幕 view only
        opens if the user clicks the notification action (no forced desktop popup when OpenCode is not in front)."""
        self.event("help_requested", title=title, reason=reason)
        if view_is_open:
            run(["notify-send", "--app-name=OpenCode", "-i", "dialog-question", "Agent 请你帮忙",
                 f"{title}：{reason or '需要你来操作一步'}\n在「Agent 屏幕」里做完后点窗口上方的「交还 Agent」。"], self.notify_env)
            return
        threading.Thread(target=self._notify_help, args=(title, reason), daemon=True, name="notify-help").start()

    def _notify_help(self, title, reason):
        try:
            proc = subprocess.run(
                ["notify-send", "--app-name=OpenCode", "-i", "dialog-question", "-A", "open=打开 Agent 屏幕",
                 "Agent 请你帮忙",
                 f"{title}：{reason or '需要你来操作一步'}\n点此通知在「Agent 屏幕」里查看，做完后点「交还 Agent」。"],
                env=self.notify_env, capture_output=True, text=True, check=False, timeout=600,
            )
            if "open" in (proc.stdout or "").split():
                self.notify_show.set()
        except Exception:  # noqa: BLE001 - notification daemon unavailable or timed out
            pass

    def disconnect(self):
        try:
            if self.x is not None:
                self.x.close()      # its shields go with the connection
        except Exception:  # noqa: BLE001 - the connection is gone either way
            pass
        self.x, self.backdrop, self.decor, self.sessions, self.shields, self.cover = None, None, {}, {}, {}, None
        self.looked = {}

    @property
    def screen(self):
        """The private screen's size now: asked of the root window, since RandR resizes it after the connection opened
        (the connection's own screen record keeps the size it had then)."""
        g = self.connect().screen().root.get_geometry()
        return g.width, g.height

    def windows(self):
        """Managed windows on the private screen, all of them the agents' (it shows nothing else): id -> Win."""
        return read_windows(self.connect(), self.atoms, self.looked)

    def decorate(self, wid, on):
        """Keep or drop the window manager's title bar (an EWMH-aware WM applies it at once). A card's bar is its
        header; any window without a bar keeps its own title bar so it stays labeled."""
        if self.decor.get(wid, True) == on:
            return False
        from Xlib import error
        motif, gone = self.atoms["_MOTIF_WM_HINTS"], error.CatchError(error.BadWindow)      # it closed meanwhile
        w = self.connect().create_resource_object("window", wid)
        if on:
            w.delete_property(motif, onerror=gone)
        else:
            w.change_property(motif, motif, 32, [2, 0, 0, 0, 0], onerror=gone)      # flags=decorations, decorations=none
        self.x.flush()
        self.decor[wid] = on
        return True

    def move(self, win, x, y, width=-1):
        """Place a window's frame at x, y (and give it a width); only when it is not there already."""
        if (win.x, win.y) != (x, y) or (width != -1 and width != win.w):
            w = width - win.extents[0] - win.extents[1] if width != -1 else -1
            run(["wmctrl", "-ir", hex(win.wid), "-e", f"0,{x},{y},{w},-1"], self.private)
            return True
        return False

    def frame(self, win, x, y, width, height, layout=None):
        """Give a window's frame this place and size (its client is the frame less the decoration)."""
        if (win.x, win.y, win.w, win.h) == (x, y, width, height):
            return False
        if layout and win.wid == self.stage["selected"] and win.wid in layout[1]:
            self.moving = (win.wid, (x, y, width, height))
            self.shield(*layout)
        left, right, top, bottom = win.extents
        run(["wmctrl", "-ir", hex(win.wid), "-e",
             f"0,{x},{y},{max(1, width - left - right)},{max(1, height - top - bottom)}"], self.private)
        return True

    def place(self, windows):
        """Every card takes the whole stage (the screen beside the side panel): its bar across the top, the window
        below it (or the smaller size its agent asked for, at the stage's top left). A window that has only one size
        keeps it, centered. The card on the stage is above the curtain, the others under it; dialogs keep the place
        their app gave them."""
        pairs = pair(windows)
        # Classification must be refreshed even when layout cannot yet settle: step() still logs and opens views.
        self.young = self.unclaimed(windows, pairs, time.time())
        bars = set(pairs.values())
        apps = {wid: win for wid, win in cards_of(windows, pairs, self.mask).items() if wid not in self.young}
        changed = False
        for wid, win in apps.items():       # the panel draws the head of what the user opened there
            changed |= self.decorate(wid, wid not in pairs and not panel_of(win))
        for bar in bars:
            changed |= self.decorate(bar, False)
        width, height = self.screen
        left = self.place_panel(windows, height)
        if left is None or changed:
            self.unsettled += 1
            return pairs            # the panel is coming up, or frames change size with their title bars: next pass
        self.left, self.unsettled = left, 0
        x, y, w, h = area = (left, 0, width - left, height)
        self.replacing = replacements(windows)
        self.choose(pairs, apps, time.time())
        self.curtain(area, bool(apps))
        for wid, win in apps.items():
            head = windows[pairs[wid]].h if wid in pairs else 0
            asked = self.asked_size(pairs.get(wid))
            edge_left, edge_right, above, below = win.extents
            if panel_of(win) and not win.fixed:
                self.place_panel_card(win, windows.get(pairs.get(wid)), area, head, (windows, pairs))
                continue
            cw, ch = (min(w, asked[0] + edge_left + edge_right), min(h - head, asked[1] + above + below)) if asked \
                else (w, h - head)
            cx = x
            if win.fixed or win.transient or small(win):       # (a dialog or a small window that is a card: as it is)
                cw, ch = win.w, win.h
                cx += max(0, (w - cw) // 2)
                if (cw > w or ch + head > h) and wid not in self.too_large:
                    self.too_large.add(wid)
                    self.event("card_larger_than_stage", wid=wid, title=told_title(win), size=f"{cw}x{ch + head}",
                               stage=f"{w}x{h}")
            if wid in pairs:
                self.move(windows[pairs[wid]], cx, y, cw)
            self.frame(win, cx, y + head, cw, ch, (windows, pairs))
        self.layers(windows, pairs, apps)
        arrangement = (len(apps), self.stage["selected"], (width, height), left)
        if arrangement != self.arranged:
            self.arranged = arrangement
            self.event("stage", cards=len(apps), shown=self.stage["selected"], screen=f"{width}x{height}",
                       stage=f"{w}x{h}")
        return pairs

    def unclaimed(self, windows, pairs, now):
        """Windows of the agents' Chrome that nobody has tagged and that came a moment ago. One may be a window that a page
        of the user's opened (a sign-in): the feed tags it as theirs a moment later (cards.py, adopt). Until then it does
        not take the stage, and nothing is said of it (2026-11-24, the review: such a window's title was in events.jsonl
        and in the journal, and the Agent 屏幕 window opened for it)."""
        self.came = {wid: self.came.get(wid, now) for wid in windows}
        return {wid for wid, win in windows.items() if not win.card and wid not in pairs and not ours(win)
                and (self.unsure(wid) or (not win.kind or "chrom" in win.kind.lower()) and now - self.came[wid] < NOBODYS)}

    def unsure(self, wid):
        """Whether the feed marked a window as one that may be the user's (cards.mark_unsure): its title is not told."""
        try:
            w = self.x.create_resource_object("window", wid)
            return unsure_property(w, self.x.intern_atom("_OPENCODE_UNSURE"))
        except Exception:  # noqa: BLE001 - gone
            return True

    def stage_viewed(self, now):
        """Launch intent suppresses retries. Only a confirmed viewer can change card geometry."""
        return self.view_confirmed or self.terminal_view_size(now) is not None

    def place_panel_card(self, win, bar, area, head, layout=None):
        """A window the user opened in OpenCode's side panel is as large as the panel shows it, pixel for pixel, also
        where that is more than the stage; the panel shows its own pixels, not the screen's. Smaller than the stage it
        lies at its right and bottom: a menu that opens at the window's edge turns at the screen's edge, which is the
        same then (in the middle, a page's drop-down list did not open: test_cards_host). Larger than the stage it keeps
        the place card_input.py moved it to, so long as it fills the stage.

        While someone looks at the Agent 屏幕 (its window on the desktop, or its full view in the OpenCode terminal) the
        window on the stage has the whole stage, as an agent's has (2026-11-28, the user: 「画面要居中且能够完整看见」; it
        lay small in the bottom right corner, half of its page cut off): its page is seen whole there; the OpenCode tab
        shows it scaled meanwhile, and it is the tab's size again when nobody looks."""
        x, y, w, h = area
        view = read_view(panel_cards_dir() / panel_of(win))
        held = isinstance(view.get("hold"), (int, float)) and view["hold"] > time.time()      # an act on a frozen picture
        shown = self.stage.get("selected") == win.wid and self.stage_viewed(time.time())
        if shown:
            card_watch.mark(panel_cards_dir() / panel_of(win))     # on the stage someone has open: watched (card_watch.py)
        if not held and shown:
            if "fullscreen" in win.state:
                return
            if bar is not None:
                self.move(bar, x, y, w)
            self.frame(win, x, y + head, w, h - head, layout)
            return
        if "maximized" in win.state:                # it has no size of its own to go back to on this screen
            run(["wmctrl", "-ir", hex(win.wid), "-b", "remove,maximized_vert,maximized_horz"], self.private)
        if "fullscreen" in win.state:
            return
        left, right, above, below = win.extents
        asked = size_of(read_view(panel_cards_dir() / panel_of(win)))
        cw, ch = (asked[0] + left + right, asked[1] + above + below) if asked else (w, h - head)
        cx, cy = fill(win.x, cw, x, w), fill(win.y, ch, y + head, h - head)
        if bar is not None:
            self.move(bar, max(x, cx), max(y, min(cy, y + h) - head) if ch < h - head else y, min(cw, w))
        self.frame(win, cx, cy, cw, ch, layout)

    def paint_backdrop(self):
        """The screen behind the cards: a quiet dark background with one symbol in the middle of the stage, the agent
        screen (glyphs.agent_screen: a monitor with the agent's pointer), so an empty Agent 屏幕 view says what it is
        without words (2026-11-12, the user: "借鉴图标表示一切的风格，不需要那么多文字"; it had a title and four lines
        of explanation); behind cards only the background (the symbol would show in the gaps between them). Set once
        per connection, size, scale, the side panel's width and whether there are cards."""
        size = self.screen
        scale = screen_settings.read()["scale"] or 100
        empty = not (self.arranged and self.arranged[0])
        cover = self.cover.id if self.cover is not None else None      # a new curtain gets the picture too
        if self.backdrop == (size, scale, empty, self.left, cover):
            return
        if self.backdrop and self.backdrop[0] != size:
            self.plain_backdrop()      # resized by someone else: not the old picture, repeated, while the new one is drawn
        self.backdrop = (size, scale, empty, self.left, cover)
        try:
            from PIL import Image, ImageDraw
            from Xlib import X
        except ImportError:
            run(["xsetroot", "-solid", "#141821"], self.private)
            return
        width, height = size
        k = scale / 100                                        # the interface scale (screen_settings.py)
        image = Image.new("RGB", size, "#141821")
        draw = ImageDraw.Draw(image)
        for i in range(0, height, 4):                          # a faint vertical gradient
            shade = 20 + 10 * i // height
            draw.rectangle((0, i, width, i + 3), fill=(shade, shade + 4, shade + 13))

        if empty:
            try:
                import glyphs
                side = round(BACKDROP_GLYPH * k)
                mark = glyphs.image("agent_screen", side, BACKDROP_MARK, stroke=1.4)
                image.paste(mark, (self.left + (width - self.left - side) // 2, (height - side) // 2), mark)
            except Exception as error:  # noqa: BLE001 - no cairo: the plain background, which is still the screen
                self.event("backdrop_symbol_failed", error=f"{type(error).__name__}: {error}"[:200])
        d = self.connect()
        root = d.screen().root
        pixmap = root.create_pixmap(width, height, d.screen().root_depth)
        gc = pixmap.create_gc()
        raw = image.tobytes("raw", "BGRX")
        rows = max(1, 200_000 // (width * 4))
        for top in range(0, height, rows):
            n = min(rows, height - top)
            pixmap.put_image(gc, 0, top, width, n, X.ZPixmap, 24, 0, raw[top * width * 4:(top + n) * width * 4])
        root.change_attributes(background_pixmap=pixmap)
        root.clear_area(0, 0, width, height)
        if self.cover is not None:
            # The curtain has the same picture as its own background (behind cards it is only the shade, the same
            # across the width). Not the parent's: what the curtain gained when the screen grew stayed undrawn then
            # (2026-11-10: white from the old stage's edge to the new one).
            self.cover.change_attributes(background_pixmap=pixmap)
            self.cover.clear_area(0, 0, 0, 0)
        gc.free()
        pixmap.free()       # the root window keeps its own reference
        d.flush()

    def plain_backdrop(self):
        """The backdrop's plain colour, at once. The backdrop is a picture as large as the screen; on a screen of
        another size the X server repeats it like a tile until the new one is drawn (2026-11-10, the user, switching
        the resolution: "花屏": the title and its lines twice across and twice down for a second). Called before the
        screen is resized here, and when it was resized elsewhere."""
        d = self.connect()
        root = d.screen().root
        root.change_attributes(background_pixel=BACKDROP)
        root.clear_area(0, 0, 0, 0)
        if self.cover is not None:
            self.cover.change_attributes(background_pixel=BACKDROP)
            self.cover.clear_area(0, 0, 0, 0)
        d.flush()
        self.backdrop = None

    # ---- the screen as a whole: its bar, its settings, its size ---------------------------------------------------
    def place_panel(self, windows, height):
        """Keep the side panel (side_panel.py) running and down the left edge of the screen; returns the width it
        takes from the stage: 0 when it does not come up, None while it is coming up (cards laid out before it is
        there would all be resized again a moment later)."""
        panel = next((w for w in windows.values() if is_panel(w)), None)
        if panel is None:
            if (self.panel is None or self.panel.poll() is not None) and time.time() - self.panel_at > PANEL_WAIT:
                self.panel_at = time.time()
                argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("side_panel.py"))]
                try:
                    self.panel = subprocess.Popen(argv, env=self.bar_env, stdin=subprocess.DEVNULL,
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                  start_new_session=True)
                    self.event("side_panel_started")
                except OSError as error:
                    self.event("side_panel_failed", error=str(error))
            return None if time.time() - self.panel_at < PANEL_WAIT else 0
        self.decorate(panel.wid, False)
        self.frame(panel, 0, 0, panel.w, height)
        return panel.w

    def settings(self):
        """The screen settings (screen_settings.py): the first scale is the user's monitor's; every change any writer
        made is journaled here once, in order, with who, why, from and to (the screen journal and events.jsonl)."""
        current = screen_settings.read()
        if current["scale"] is None or not current.get("monitor_scale"):
            # The monitor's own scale also sizes the side panel, which never follows the interface scale
            monitor = screen_settings.default_scale(self.desktop)
            current = screen_settings.change(by="default", who="agent-screens",
                                             reason="the user's monitor: text at its usual physical size",
                                             monitor_scale=monitor, **({"scale": monitor} if current["scale"] is None else {}))
        if self.settings_seen is None:
            try:
                self.settings_seen = int(self.journaled.read_text())
            except (OSError, ValueError):
                self.settings_seen = 0
        entries = [entry for entry in current["history"] if isinstance(entry, dict)
                   and isinstance(entry.get("seq"), int) and entry["seq"] > self.settings_seen]
        for entry in entries:
            self.record("screen_setting", entry)
        if entries or current["seq"] < self.settings_seen:
            self.settings_seen = current["seq"]
            try:
                self.journaled.write_text(str(self.settings_seen))
            except OSError:
                pass
        return current

    @property
    def journaled(self):
        return Path(self.log).with_name("screen.journaled")

    def record(self, name, entry):
        """A change of the screen: events.jsonl and the screen journal (kind "screen"), where Trace and opencode-replay
        read what happened on the agent screen."""
        self.event(name, **entry)
        try:
            if self.journal is None:
                from screen_journal import Journal
                self.journal = Journal()
            actor = {"user": "human", "agent": "agent"}.get(entry.get("by"), "app")
            card = entry.get("window")             # what happened to one window is also found under its owner
            self.journal.event("screen", "agent-screens", t=entry.get("ts"), actor=actor, keyframe=True, card=card,
                               owner=owner_of(card) if card else None, change=name,
                               **{k: v for k, v in entry.items() if k != "ts"})
        except Exception as error:  # noqa: BLE001 - events.jsonl still has it
            self.event("journal_failed", error=f"{type(error).__name__}: {error}"[:200])

    def view_dir(self):
        return Path(self.view_env["XDG_RUNTIME_DIR"]) / ("opencode-agent-view" + self.private["DISPLAY"].replace(":", "-"))

    def view_pid(self, name):
        try:
            pid = int((self.view_dir() / name).read_text().strip())
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError):
            return None

    def view_follows(self):
        """Whether the view's stream follows a resized screen (x11vnc -xrandr; the launcher before 2026-11-09 scaled
        the screen instead and would keep showing the old size)."""
        pid = self.view_pid("server.pid")
        try:
            return pid is not None and b"-xrandr" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return False

    def viewer_size(self):
        """The Agent 屏幕 window's size on the user's desktop (all picture: the viewer draws nothing else), or None."""
        pid = self.view_pid("viewer.pid")
        out = run(["xdotool", "search", "--onlyvisible", "--pid", str(pid)], self.desktop) if pid else None
        best = None
        for wid in (out.stdout.split() if out and out.returncode == 0 else [])[:8]:
            geometry = run(["xdotool", "getwindowgeometry", "--shell", wid], self.desktop)
            values = dict(line.split("=", 1) for line in (geometry.stdout.split() if geometry else []) if "=" in line)
            if values.get("WIDTH", "").isdigit() and values.get("HEIGHT", "").isdigit():
                size = (int(values["WIDTH"]), int(values["HEIGHT"]))
                if best is None or size[0] * size[1] > best[0] * best[1]:
                    best = size
        return best

    def terminal_view_size(self, now):
        """The size the OpenCode terminal's full view shows the screen at (screen_feed.py writes it while a client
        looks), or None when nobody looks there."""
        record = stage.read_json(self.run_dir / "terminal-view.json")
        size = record.get("size")
        if not isinstance(record.get("ts"), (int, float)) or now - record["ts"] > 3 or not isinstance(size, list) \
                or len(size) != 2 or not all(isinstance(v, int) for v in size):
            return None
        return size[0], size[1]

    def follow(self):
        """The screen's size: the Agent 屏幕 window's (1:1, so the view is never scaled) once the window kept a size for
        two looks (the user may still be dragging it), else the size the OpenCode terminal's full view shows it at,
        or the fixed resolution chosen; within the screen's limits."""
        now = time.time()
        if now - self.followed_at < FOLLOW_EVERY:
            return
        self.followed_at = now
        size = self.screen
        if self.size_seen and size != self.size_seen:
            # Not made here (those update size_seen): the launcher opening the view, or someone's xrandr
            self.record("screen_resized", {"what": "screen_size", "from": f"{self.size_seen[0]}x{self.size_seen[1]}",
                                           "to": f"{size[0]}x{size[1]}", "by": "other",
                                           "reason": "resized outside agent-screens (the Agent 屏幕 view opening at "
                                                     "three quarters of the monitor, or xrandr)", "ts": now})
        self.size_seen = size
        current = screen_settings.read()
        fixed = screen_settings.parse_size(current["resolution"])
        if fixed:
            target, by, reason = fixed, current.get("by") or "user", f"resolution {current['resolution']}"
        else:
            size, where = (self.viewer_size() if self.view_follows() else None), "the Agent 屏幕 window"
            if size is None:
                size, where = self.terminal_view_size(now), "the view in the OpenCode terminal"
            if size is None or size != self.pending_size:
                self.pending_size = size
                return
            target, by, reason = size, "viewer", f"{where} is {size[0]}x{size[1]}"
        if not getattr(self, "screen_max", None):
            limits = screen_settings.screen_limits(self.private)
            self.screen_max = limits["maximum"] if limits else None
        before = self.screen
        if not self.screen_max or screen_settings.fit(target, self.screen_max) == before:
            return
        self.plain_backdrop()
        done = screen_settings.set_screen_size(self.private, *target)
        if done:
            self.size_seen = done
        if done and done != before:
            self.record("screen_resized", {"what": "screen_size", "from": f"{before[0]}x{before[1]}",
                                           "to": f"{done[0]}x{done[1]}", "by": by, "reason": reason, "ts": now})
        elif not done:
            self.event("screen_resize_failed", to=f"{target[0]}x{target[1]}")

    # ---- the one view on the desktop -----------------------------------------------------------------------------
    def view_open(self):
        out = run([self.view, "--status"], self.view_env)
        return bool(out and out.returncode == 0)

    def session_of_window(self, wid, win=None, bar=None):
        """The session an agent window is a card of, or None; found as cards.py's session_for finds it: the card.json of its
        control directory (its tag, or the session its bar was started for: the agents' Chrome pages), else the session of
        the command that started it (_NET_WM_PID, else the X client's pid: a window without _NET_WM_PID)."""
        try:
            d = self.connect()
            return panel_watchers.window_session(
                [lambda: allowed_control_dir(win.control) if win is not None and win.control else None,
                 lambda: self.card_dir(bar) if bar else None],
                [lambda: window_pid(d, self.atoms, wid), lambda: client_pid(d, wid)],
                self.started_by)
        except Exception:  # noqa: BLE001 - the window or the screen went away
            return None

    def show(self):
        """Open the Agent screen window without taking the keyboard (the user may be typing elsewhere). It gets a
        systemd scope of its own: the view belongs to the user's desktop session, not to this service."""
        argv = [self.view, "--background"]
        if self.scoped or user_scopes.usable(self.view_env):     # a no at start is asked again
            self.scoped = True
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                    f"--unit=opencode-agent-view-{os.getpid()}-{int(time.time())}", *argv]
        try:
            subprocess.Popen(argv, env=self.view_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            self.event("view_failed", error=str(error))
            return
        self.event("view_opened", by="agent_window")

    def event(self, name, **fields):
        row = {"t": round(time.time(), 3), "event": name, **fields}
        try:
            with open(self.log, "a") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass
        print(json.dumps(row, ensure_ascii=False), flush=True)

    # ---- one pass -----------------------------------------------------------------------------------------------
    def step(self):
        try:
            self.paint_backdrop()
        except Exception as error:  # noqa: BLE001 - a plain background is fine; never stop laying out for it
            self.event("backdrop_failed", error=f"{type(error).__name__}: {error}"[:200])
        try:
            self.settings()
            self.follow()
            windows = self.windows()
            self.forget_reused(windows)
            self.moving = None
            pairs = self.place(windows)
            self.start_bars(windows, pairs)
            self.shield(windows, pairs)
            self.hints()
        except Exception as error:  # noqa: BLE001 - the private screen restarted: reconnect on the next pass
            self.event("screen_unavailable", error=f"{type(error).__name__}: {error}"[:200])
            self.disconnect()
            return
        # (a small window counts when it is a card: a prompt that stands alone, cards_of)
        apps = cards_of(windows, pairs, self.mask)
        agents = {wid: w for wid, w in windows.items() if not ours(w) and not panel_of(w, windows)
                  and (not small(w) or wid in apps) and wid not in self.young}
        now = time.time()
        for wid, w in windows.items():              # the user's own, in OpenCode's side panel: they look at it there
            if panel_of(w) and wid not in self.panel_seen:
                self.panel_seen.add(wid)
                if w.replaces or wid in self.replacing.values():
                    continue                # the same card, a new release's host (mirror_relaunch.py): nothing opened
                self.record("window_opened", {"what": "window", "window": f"panel:{panel_of(w)}", "wid": wid, "by": "user",
                                              "reason": "opened in OpenCode's side panel", "ts": now})
        self.panel_seen &= set(windows)
        if now - self.view_checked >= VIEW_EVERY or (agents and not self.view_was):
            self.view_checked, self.view_was = now, self.view_open()
            self.view_confirmed = self.view_was
        if self.stage_viewed(now):
            # Someone looks at the agent screen: the user's cards there are in sight (on the stage, or as pictures in its
            # sidebar, which is drawn on this screen and so is "shown" whether or not anyone looks): watched while so
            # (card_watch.py; Codex on pull request 68).
            for w in windows.values():
                if panel_of(w):
                    card_watch.mark(panel_cards_dir() / panel_of(w))
        # Open: a status check said so. Opening the view sets view_was at once (so that its status is not asked on every
        # pass while it comes up), which is no word of the view's: only a check that found it open ends the start (Codex on
        # wjxssb/opencode-setup#76, round 3: the pass after the launch took the launch's own word, cleared opened_at, and
        # the next check's "not open" counted as the user closing it: no retry, no word to the session).
        is_open = self.view_was and (self.view_confirmed or not self.opened_at)
        session_of = lambda wid: self.session_of_window(wid, agents[wid], pairs.get(wid))      # noqa: E731
        if is_open:
            self.opened_at = 0.0          # seen open: from now on a closed view means the user closed it
            self.failed_starts, self.retry_at = 0, 0.0
        elif self.opened_at and now - self.opened_at < STARTING:
            is_open = True                # still coming up
        elif self.opened_at:
            # It never came up: nothing the user closed (2026-12-03, the audit: this counted as their closing it, and no
            # agent window was shown for REOPEN_AFTER). The windows it was opened for are looked at again, and the view
            # is tried again later, a little longer each time.
            self.opened_at, self.was_open = 0.0, False
            self.failed_starts += 1
            # (the exponent capped first: after some 1,000 failed starts 2 ** n no longer fits a float, Codex on #76)
            self.retry_at = now + min(RETRY_MOST, RETRY_FIRST * 2 ** min(self.failed_starts - 1, 20))
            self.waiting.keep(list(agents), agents, session_of)
            self.event("view_did_not_open", tries=self.failed_starts, again_in=round(self.retry_at - now), windows=len(agents))
        if self.was_open and not is_open and agents:
            self.closed_at = now           # the user closed the view while the agent was working: respect that
            # What the view was showing when they closed it: the session is told nobody sees these now, but they are
            # never a reason to open it again — they had their place on the screen (Codex on #76, round 15).
            self.shown_in_view = set(agents)
            self.event("view_closed_by_user", windows=len(agents))
        new = [wid for wid in agents if wid not in self.known]
        watching = panel_watchers.watched()
        open_panels = panel_watchers.present()
        notify_show = getattr(self, "notify_show", None)
        if notify_show is not None and notify_show.is_set():
            notify_show.clear()
            if not is_open:
                self.show()
                self.opened_at = now
                is_open = self.view_was = True
                self.view_confirmed = False
        if is_open:
            self.waiting.clear()            # the view is there: every agent window is in sight in it
            self.shown_in_view = set()
        else:
            # Never auto-open the desktop Agent 屏幕 window (2026-12-24 decision #1): when OpenCode is open with the
            # side panel closed, the corner icon lights green; when no OpenCode window is open, stay quiet until a help
            # notification is clicked or the user opens Agent 屏幕 from the menu.
            fresh = [wid for wid in new if wid not in self.waiting]
            self.waiting.keep(list(agents), agents, session_of, now=time.monotonic(), quiet=self.shown_in_view,
                              watching=watching, open_panels=open_panels)
            if fresh and self.in_panel_told != frozenset(fresh):
                self.in_panel_told = frozenset(fresh)
                sessions_fresh = [session_of(wid) for wid in fresh]
                waits = len(self.waiting.pending & set(fresh))
                if all(panel_watchers.in_sight(s, watching) for s in sessions_fresh):
                    reason = "in_side_panel"
                elif any(s and s in open_panels for s in sessions_fresh):
                    reason = "sidebar_closed"
                else:
                    reason = "no_auto_popup"
                self.event("view_not_opened", reason=reason, windows=len(fresh),
                           **({"waiting_for_panel": waits} if waits else {}))
        for wid in new:
            self.event("agent_window", wid=wid, controlled=wid in pairs,
                       **({} if self.unsure(wid) else {"title": agents[wid].title}))
        for wid, bar in pairs.items():
            state = self.card_state(bar)
            if wid in agents and asks_for_help(state, now) and self.helped.get(wid) != state["ts"]:
                # Asked in a session whose side panel is open, the window is in sight there: its tab came to the front, and
                # OpenCode tells the user itself. A closed one opens for it within GRACE_NEW_WINDOW_S. When no OpenCode
                # panel handles it, send a clickable desktop notification instead of forcing a window open.
                sess = session_of(wid)
                if panel_watchers.in_sight(sess, watching):
                    self.helped[wid] = state["ts"]
                    self.event("help_requested", title=agents[wid].title, reason=state.get("reason"), where="side_panel")
                    continue
                if (watching or (sess and sess in open_panels)) and now - state["ts"] < panel_watchers.GRACE_NEW_WINDOW_S:
                    continue
                self.helped[wid] = state["ts"]
                self.ask_user(agents[wid].title, state.get("reason"), is_open)
        self.known = set(agents)
        self.tell_unseen(is_open, now, watching=watching, open_panels=open_panels)
        self.decor = {wid: on for wid, on in self.decor.items() if wid in windows}
        self.sessions = {wid: session for wid, session in self.sessions.items() if wid in windows}
        self.helped = {wid: ts for wid, ts in self.helped.items() if wid in windows}
        self.held = {wid: mode for wid, mode in self.held.items() if wid in windows}
        self.too_large &= set(windows)
        self.was_open = is_open

    def tell_unseen(self, is_open, now, watching=None, open_panels=None):
        """The sessions whose windows nobody sees now (the view is shut, no side panel shows them) are written down
        for the in-sight plugin, which tells the session with its next shell command's result
        (panel_watchers.write_unseen); said once in the log each time it changes."""
        watching = panel_watchers.watched() if watching is None else watching
        open_panels = panel_watchers.present() if open_panels is None else open_panels
        unseen = {} if is_open or not self.waiting.sessions else self.waiting.unseen(watching)
        unseen = {s: w for s, w in unseen.items() if not set(w) <= self.waiting.pending}
        in_panel = {s for s in unseen if s and s in open_panels}
        if now < self.retry_at:
            why = "view_did_not_open"
        elif self.closed_at and now - self.closed_at <= REOPEN_AFTER:
            why = "view_closed_by_user"
        elif in_panel:
            why = "sidebar_closed"
        else:
            why = "no_auto_popup"
        again = max(self.retry_at, self.closed_at + REOPEN_AFTER) if unseen and (why in ("view_did_not_open", "view_closed_by_user")) else None
        told = (tuple(sorted((s, tuple(sorted(w))) for s, w in unseen.items())), why if unseen else None, tuple(sorted(in_panel)))
        if told == self.unseen_told and (not unseen or now - self.unseen_at < UNSEEN_EVERY):
            return
        if told != self.unseen_told and unseen:
            self.event("agent_windows_unseen", why=why, windows=sum(len(w) for w in unseen.values()),
                       sessions=len([s for s in unseen if s]),
                       **({"again_in": round(again - now)} if again is not None else {}))
        try:
            panel_watchers.write_unseen(unseen, why, again, self.run_dir / "unseen.json", now, in_panel=in_panel)
        except OSError as error:
            self.event("unseen_not_written", error=str(error)[:200])
        self.unseen_told, self.unseen_at = told, now

    def close_all(self):
        self.disconnect()   # the view belongs to the user's desktop session; this service never closes it


class Recording:
    """A helper of this service as its child: the screen recorder (agent_recorder.py) or the screen feed
    (screen_feed.py). Started with the service, restarted if it dies (at most every RESTART seconds), stopped with
    it."""
    RESTART = 30

    def __init__(self, private, auth, log, script="agent_recorder.py", more=()):
        self.name = script.removesuffix(".py").split("_")[-1]
        self.argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name(script)),
                     "--display", private, "--auth", auth or "", *more]
        self.log, self.proc, self.started = log, None, 0.0

    def keep_alive(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        if time.time() - self.started < self.RESTART:
            return
        if self.proc is not None:
            print(json.dumps({"event": f"{self.name}_exited", "code": self.proc.returncode}), flush=True)
        self.started = time.time()
        try:
            self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=open(self.log, "ab"))
        except OSError as error:
            print(json.dumps({"event": f"{self.name}_failed", "error": str(error)}), flush=True)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def desktop_from_manager():
    """The desktop session's DISPLAY/XAUTHORITY as the systemd user manager holds them (GNOME imports them)."""
    env = {}
    # The user manager is reached through XDG_RUNTIME_DIR (and the session bus when set); without them the query
    # fails and no desktop is ever found (2026-11-07: the first live start waited forever).
    probe = {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
                         "HOME": os.environ.get("HOME") or str(Path.home())}
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        probe["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    out = run(["systemctl", "--user", "show-environment"], probe)
    for line in (out.stdout if out else "").splitlines():
        key, _, value = line.partition("=")
        if key in ("DISPLAY", "XAUTHORITY") and value and not value.startswith("$'"):
            env[key] = value
    return env


class Doorbell:
    """Rings when somebody writes panel.json (a click in the side panel, input from OpenCode's panel): inotify on its
    directory, waited on. Without it (the machine's watches are used up) the file is looked at forty times a second."""
    MOVED_TO, CLOSE_WRITE = 0x80, 0x08

    def __init__(self, path):
        self.fd = -1
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                return
            if libc.inotify_add_watch(fd, os.fsencode(Path(path).parent), self.MOVED_TO | self.CLOSE_WRITE) < 0:
                os.close(fd)
                return
            self.fd = fd
        except (OSError, AttributeError):
            pass

    def wait(self, seconds):
        if self.fd < 0:
            time.sleep(min(seconds, 0.025))
            return
        if select.select([self.fd], [], [], seconds)[0]:
            try:
                while os.read(self.fd, 65536):
                    pass
            except BlockingIOError:
                pass


def nap(seconds, bell, before):
    """Wait for the next pass; a request ends it at once, also one written since `before` (what panel.json's time was
    when the last pass began)."""
    until = time.monotonic() + seconds
    while mtime(stage.requests_path()) == before:
        left = until - time.monotonic()
        if left <= 0:
            return
        bell.wait(left)


def mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def keep_apart(args, live):
    """The user's screen settings, screen journal and events.jsonl belong to the live agent screen. A tiler on another X
    server (a test's) keeps its own in its run dir unless the environment or --log names them (2026-11-10: tests'
    tilers wrote four copies of the settings history, and four resizes "by user" of their 2560x1440 test screen to the
    user's fixed resolution, into the user's screen journal)."""
    if args.private == live:
        args.log = args.log or str(Path.home() / ".local/state/opencode-agent-screens/events.jsonl")
        return
    own = Path(args.run_dir)
    os.environ.setdefault("OPENCODE_DEVICE_CARDS", str(own / "device-cards"))
    os.environ.setdefault("OPENCODE_AGENT_SCREEN_SETTINGS", str(own / "screen.json"))
    os.environ.setdefault("OPENCODE_SCREEN_JOURNAL", str(own / "journal"))    # also the recorder's: it inherits these
    screen_settings.PATH = Path(os.environ["OPENCODE_AGENT_SCREEN_SETTINGS"])
    args.log = args.log or str(own / "events.jsonl")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--private", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    parser.add_argument("--private-auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    parser.add_argument("--desktop", default=os.environ.get("OPENCODE_DESKTOP_DISPLAY"))
    parser.add_argument("--desktop-auth", default=os.environ.get("OPENCODE_DESKTOP_XAUTHORITY"))
    parser.add_argument("--run-dir", default=str(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                                                 / "opencode-agent-screens"))
    parser.add_argument("--log", default=None, help="events.jsonl (the live screen's: ~/.local/state/opencode-agent-"
                                                    "screens/; another screen's: in --run-dir)")
    parser.add_argument("--view", default=shutil.which("opencode-agent-view") or str(Path.home() / ".local/bin/opencode-agent-view"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-recorder", action="store_true", help="do not record the agent screen (agent_recorder.py)")
    args = parser.parse_args(argv)
    keep_apart(args, parser.get_default("private"))
    Path(args.log).parent.mkdir(parents=True, exist_ok=True)
    recording = None if args.no_recorder or args.once or os.environ.get("OPENCODE_AGENT_RECORDER") == "0" else \
        Recording(args.private, args.private_auth, str(Path(args.log).with_name("recorder.log")))
    # The screen as pictures and input for the view inside the OpenCode terminal (screen_feed.py)
    feed = None if args.once or os.environ.get("OPENCODE_AGENT_FEED") == "0" else \
        Recording(args.private, args.private_auth, str(Path(args.log).with_name("feed.log")), "screen_feed.py",
                  ("--socket", str(Path(args.run_dir) / "feed.sock")))
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    screens = None
    waiting = False
    bell = Doorbell(stage.requests_path())
    try:
        while not stop:
            desktop = ({"DISPLAY": args.desktop, **({"XAUTHORITY": args.desktop_auth} if args.desktop_auth else {})}
                       if args.desktop else desktop_from_manager())
            if not desktop.get("DISPLAY"):
                if not waiting:
                    print(json.dumps({"event": "waiting_for_desktop"}), flush=True)
                    waiting = True
                time.sleep(5)       # no desktop session yet (a login screen): nothing to show on
                continue
            if waiting:
                print(json.dumps({"event": "desktop_found", "display": desktop["DISPLAY"]}), flush=True)
                waiting = False
            if screens is None or screens.desktop.get("DISPLAY") != desktop["DISPLAY"]:
                if screens:
                    screens.close_all()
                screens = Screens(args.private, args.private_auth, desktop, args.run_dir, args.view, args.log)
            asked = mtime(stage.requests_path())
            screens.step()
            for helper in (recording, feed):
                if helper:
                    helper.keep_alive()
            if args.once:
                break
            nap(SETTLE if 0 < screens.unsettled < 5 else POLL, bell, asked)
    finally:
        if screens:
            screens.close_all()
        for helper in (recording, feed):
            if helper:
                helper.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
