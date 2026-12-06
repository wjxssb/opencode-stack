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
title bar dropped. Windows without a bar keep their title bar. Cards are packed in shelves without overlap; when they
cannot all fit, the rest are cascaded so that every header stays visible; a card the user maximized (⤢ on its bar)
covers the screen.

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
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

POLL = 0.35
VIEW_EVERY = 2.0               # how often the desktop view's state is asked (a subprocess)
MIN_SIZE = (200, 150)          # smaller managed windows (a page's dialog) are left where their app put them
GAP = 8                        # pixels between cards on the private screen
CASCADE = 56                   # offset between cards that did not fit (each header stays visible)
REOPEN_AFTER = 600             # after the user closes the view, new agent windows do not reopen it for this long
STARTING = 20                  # a view opened this recently counts as open while its window comes up
BAR_PREFIX = "控制 · "
# Control directories a tagged window may name: its server's own state (agent Chrome leases, sandboxes). A tag
# naming anything else gets no bar: the bar writes control.json there.
CONTROL_ROOTS = (Path.home() / ".local/state/opencode-browser-agent/control", Path("/tmp"))
SHIELDED = ("agent", "paused", "unknown")   # who-operates states in which the user's input is kept off the window


def run(args, env, timeout=5):
    try:
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


class Win:
    """A managed window: its title and its frame (the window plus the decoration the window manager adds); card and
    control are its _OPENCODE_CARD / _OPENCODE_CONTROL_DIR tags, when its server set them."""
    __slots__ = ("wid", "title", "x", "y", "w", "h", "extents", "card", "control")

    def __init__(self, wid, title, x, y, w, h, extents, card=None, control=None):
        self.wid, self.title, self.extents, self.card, self.control = wid, title, extents, card, control
        left, right, top, bottom = extents
        self.x, self.y, self.w, self.h = x - left, y - top, w + left + right, h + top + bottom

    def __repr__(self):
        return f"Win({hex(self.wid)}, {self.title!r}, {self.x},{self.y} {self.w}x{self.h})"


def pair(windows):
    """{window id: bar id}: a bar and a window tagged with the same card id, else every bar "控制 · T" whose window
    "T" (or capkit's "T [WxH @Sx]") is on the screen."""
    bars = sorted((w for w in windows.values() if w.title.startswith(BAR_PREFIX)), key=lambda w: w.wid)
    pairs = {}
    for bar in bars:
        if bar.card:
            for win in sorted(windows.values(), key=lambda w: w.wid):
                if win.wid not in pairs and win.wid != bar.wid and not win.title.startswith(BAR_PREFIX) \
                        and win.card == bar.card:
                    pairs[win.wid] = bar.wid
                    break
            continue
        target = bar.title[len(BAR_PREFIX):]
        for win in sorted(windows.values(), key=lambda w: w.wid):
            if win.wid not in pairs and not win.title.startswith(BAR_PREFIX) and \
                    (win.title == target or win.title.startswith(target + " [")):
                pairs[win.wid] = bar.wid
                break
    return pairs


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
    for root in CONTROL_ROOTS:
        try:
            path.relative_to(root.resolve() if root.exists() else root)
        except ValueError:
            continue
        return path
    return None


def open_display(name, auth):
    """An Xlib connection to the private screen (with its own Xauthority) and the atoms used here."""
    from Xlib import display
    saved = os.environ.get("XAUTHORITY")
    if auth:
        os.environ["XAUTHORITY"] = auth
    try:
        d = display.Display(name)
    finally:
        if saved is None:
            os.environ.pop("XAUTHORITY", None)
        else:
            os.environ["XAUTHORITY"] = saved
    return d, {atom: d.intern_atom(atom) for atom in (
        "_NET_CLIENT_LIST", "_NET_WM_NAME", "UTF8_STRING", "_NET_FRAME_EXTENTS", "_MOTIF_WM_HINTS", "_NET_WM_PID",
        "_OPENCODE_CARD", "_OPENCODE_CONTROL_DIR")}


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


def read_windows(d, atoms):
    """Managed windows on a screen: id -> Win. Not filtered by WM_CLASS: Chrome takes its class from whoever
    launched it."""
    from Xlib import X, Xatom
    root = d.screen().root
    listed = root.get_full_property(atoms["_NET_CLIENT_LIST"], X.AnyPropertyType)
    found = {}
    for wid in (listed.value if listed else []):
        try:
            w = d.create_resource_object("window", wid)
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
            found[int(wid)] = Win(int(wid), title, -at.x, -at.y, g.width, g.height, extents,
                                  text_property(w, atoms["_OPENCODE_CARD"]) if "_OPENCODE_CARD" in atoms else None,
                                  text_property(w, atoms["_OPENCODE_CONTROL_DIR"]) if "_OPENCODE_CONTROL_DIR" in atoms
                                  else None)
        except Exception:  # noqa: BLE001 - the window closed while it was read
            continue
    return found


def window_pid(d, atoms, wid):
    from Xlib import X
    try:
        pid = d.create_resource_object("window", wid).get_full_property(atoms["_NET_WM_PID"], X.AnyPropertyType)
    except Exception:  # noqa: BLE001 - gone
        return None
    return pid.value[0] if pid and len(pid.value) else None


def session_of(pid):
    """The session directory a control bar process was started for (its --session argument: capkit's CLI)."""
    try:
        argv = Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
    except (OSError, ValueError, TypeError):
        return None
    return Path(argv[argv.index("--session") + 1]) if "--session" in argv[:-1] else None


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


def layout(cards, screen):
    """Positions for cards [(id, width, height)] on a screen (width, height): shelves left to right, top to bottom;
    a card that fits nowhere joins a cascade from the top left. Returns {id: (x, y)} and the ids that overflowed."""
    width, height = screen
    x = y = shelf = 0
    spots, overflow = {}, []
    for cid, w, h in cards:
        if x + w > width and x:                         # this shelf is full: try the next one
            if y + shelf + GAP + h <= height:
                x, y, shelf = 0, y + shelf + GAP, 0
        if x + w <= width and y + h <= height or not spots and not overflow:
            spots[cid] = (x, y)
            x, shelf = x + w + GAP, max(shelf, h)
        else:
            overflow.append(cid)
    for i, cid in enumerate(overflow, 1):
        w, h = next((w, h) for c, w, h in cards if c == cid)
        spots[cid] = (max(0, min(i * CASCADE, width - w)), max(0, min(i * CASCADE, height - h)))
    return spots, overflow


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
                         "HOME": os.environ.get("HOME") or str(Path.home())}
        self.log = log
        self.known = set()          # agent windows already seen
        self.decor = {}             # window id -> decorated (as last set here)
        self.was_open = False
        self.closed_at = 0.0
        self.opened_at = 0.0
        self.x = None               # Xlib connection to the private screen
        self.backdrop = None
        self.sessions = {}          # control bar window -> its session directory (control.json), or None
        self.helped = {}            # agent window -> the help request (its control ts) already shown to the user
        self.spawned = {}           # card id -> {"proc", "seen"}: bars started here for tagged windows
        self.shields = {}           # agent window -> {"win", "box"}: the input-only cover while the agent holds it
        self.held = {}              # agent window -> its last who-operates mode (focus moves on a change)
        self.restore = {}           # agent window -> its client size before the user maximized it
        self.view_checked, self.view_was = 0.0, False
        self.bar_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": private,
                        "HOME": os.environ.get("HOME") or str(Path.home()), "GDK_BACKEND": "x11", "NO_AT_BRIDGE": "1",
                        "GSETTINGS_BACKEND": "memory", "XDG_RUNTIME_DIR": str(self.run_dir),
                        **({"XAUTHORITY": private_auth} if private_auth else {})}
        runtime = self.view_env["XDG_RUNTIME_DIR"]
        self.notify_env = {**self.desktop, "DBUS_SESSION_BUS_ADDRESS": os.environ.get(
            "DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus", "XDG_RUNTIME_DIR": runtime}
        # The state, not the exit code: a manager that cannot be reached also exits 1, like a degraded one.
        state = run(["systemctl", "--user", "is-system-running"], self.view_env)
        self.scoped = bool(shutil.which("systemd-run")) and bool(state) and state.stdout.strip() in ("running", "degraded")

    # ---- the private screen -------------------------------------------------------------------------------------
    def connect(self):
        if self.x is None:
            self.x, self.atoms = open_display(self.private["DISPLAY"], self.private_auth)
        return self.x

    def card_state(self, bar):
        """Who operates a card: the control.json of the session its bar process was started for."""
        session = self.card_dir(bar)
        return control_state(session) if session else {}

    def card_dir(self, bar):
        if bar not in self.sessions:
            self.sessions[bar] = session_of(window_pid(self.connect(), self.atoms, bar))
        return self.sessions[bar]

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
        barred = {w.card for w in windows.values() if w.title.startswith(BAR_PREFIX) and w.card}
        live = set()
        for wid, win in windows.items():
            if not win.card or win.title.startswith(BAR_PREFIX):
                continue
            live.add(win.card)
            if wid in pairs or win.card in barred or not win.control:
                continue
            started = self.spawned.get(win.card)
            if started and started["proc"].poll() is None:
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
            label = card.get("title") if isinstance(card.get("title"), str) else win.title
            argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("control_bar.py")),
                    "--session", str(directory), "--title", label[:80], "--card", win.card]
            try:
                proc = subprocess.Popen(argv, env=self.bar_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as error:
                self.event("bar_failed", card=win.card, error=str(error))
                continue
            self.spawned[win.card] = {"proc": proc, "seen": now}
            self.event("bar_started", card=win.card, title=label)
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

    def shield(self, windows, pairs):
        """Cover each card the agent holds with an input-only window (it draws nothing, so the view and the screen
        journal never see it); remove it when the user holds the card and give the window the keyboard. A click or
        key on a shield is a hint for the card's bar (hint.json): it points at 「我来操作」."""
        from Xlib import X
        d = self.connect()
        want = {}
        for wid, bar in pairs.items():
            if wid not in windows:
                continue
            state = self.card_state(bar)
            mode = state.get("mode", "agent") if state else "agent"
            mode = mode if mode in ("agent", "human", "paused") else "unknown"
            if self.held.get(wid) not in (None, mode) and mode == "human":
                run(["wmctrl", "-ia", hex(wid)], self.private)        # the user's turn: typing goes to the window
            self.held[wid] = mode
            if mode in SHIELDED:
                want[wid] = windows[wid]
        for wid in [w for w in self.shields if w not in want]:
            try:
                self.shields.pop(wid)["win"].destroy()
            except Exception:  # noqa: BLE001 - the connection was reset
                pass
        for wid, win in want.items():
            box = (win.x, win.y, max(1, win.w), max(1, win.h))
            entry = self.shields.get(wid)
            if entry is None:
                cover = d.screen().root.create_window(
                    box[0], box[1], box[2], box[3], 0, 0, window_class=X.InputOnly, visual=X.CopyFromParent,
                    override_redirect=1, event_mask=X.ButtonPressMask | X.KeyPressMask)
                cover.change_property(self.atoms["_NET_WM_NAME"], self.atoms["UTF8_STRING"], 8, b"opencode-shield")
                cover.map()
                entry = self.shields[wid] = {"win": cover, "box": box, "bar": pairs[wid]}
                try:                       # the keyboard leaves the window the agent now holds
                    focus = d.get_input_focus().focus
                    if getattr(focus, "id", None) == wid:
                        d.set_input_focus(cover, X.RevertToPointerRoot, X.CurrentTime)
                except Exception:  # noqa: BLE001
                    pass
            elif entry["box"] != box:
                entry["win"].configure(x=box[0], y=box[1], width=box[2], height=box[3])
                entry["box"] = box
            entry["bar"] = pairs[wid]
            try:
                entry["win"].configure(sibling=self.frame_of(wid).id, stack_mode=X.Above)
            except Exception:  # noqa: BLE001 - restacked on the next pass
                pass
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

    # ---- size: a card the user maximized covers the screen --------------------------------------------------------
    def maximized(self, bar):
        caps = self.card_file(bar, "card.json").get("caps") or {}
        return bool(isinstance(caps, dict) and caps.get("maximize") and self.card_file(bar, "view.json").get("maximized"))

    def ask_user(self, title, reason, view_is_open):
        """The agent handed a window to the user with a request: say so on the user's desktop and show the view
        (without the keyboard), even if they closed it earlier: they are being asked for something."""
        self.event("help_requested", title=title, reason=reason)
        run(["notify-send", "--app-name=OpenCode", "-i", "dialog-question", "Agent 请你帮忙",
             f"{title}：{reason or '需要你来操作一步'}\n在「Agent 屏幕」里做完后点窗口上方的「交还 Agent」。"], self.notify_env)
        if not view_is_open:
            self.show()
            self.opened_at = time.time()

    def disconnect(self):
        try:
            if self.x is not None:
                self.x.close()      # its shields go with the connection
        except Exception:  # noqa: BLE001 - the connection is gone either way
            pass
        self.x, self.backdrop, self.decor, self.sessions, self.shields = None, None, {}, {}, {}

    @property
    def screen(self):
        s = self.connect().screen()
        return s.width_in_pixels, s.height_in_pixels

    def windows(self):
        """Managed windows on the private screen, all of them the agents' (it shows nothing else): id -> Win."""
        return read_windows(self.connect(), self.atoms)

    def decorate(self, wid, on):
        """Keep or drop the window manager's title bar (an EWMH-aware WM applies it at once). A card's bar is its
        header; any window without a bar keeps its own title bar so it stays labeled."""
        if self.decor.get(wid, True) == on:
            return False
        motif = self.atoms["_MOTIF_WM_HINTS"]
        w = self.connect().create_resource_object("window", wid)
        if on:
            w.delete_property(motif)
        else:
            w.change_property(motif, motif, 32, [2, 0, 0, 0, 0])   # flags=decorations, decorations=none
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

    def resize(self, win, width, height):
        """Give a window's frame this size (its client is the frame less the decoration)."""
        if (win.w, win.h) == (width, height):
            return False
        left, right, top, bottom = win.extents
        run(["wmctrl", "-ir", hex(win.wid), "-e",
             f"0,{win.x},{win.y},{max(1, width - left - right)},{max(1, height - top - bottom)}"], self.private)
        return True

    def size(self, windows, pairs, apps):
        """A card the user maximized (⤢) takes the whole screen; the size it had comes back when they restore it.
        Returns the maximized windows (laid out at the top left, above the others)."""
        width, height = self.screen
        big = []
        for wid, bar in pairs.items():
            if wid not in apps:
                continue
            win = apps[wid]
            if self.maximized(bar):
                self.restore.setdefault(wid, (win.w, win.h))
                big.append(wid)
                if self.resize(win, width, height - windows[bar].h):
                    self.event("card_maximized", wid=wid, title=win.title)
            elif wid in self.restore:
                w, h = self.restore.pop(wid)
                self.resize(win, w, h)
                self.event("card_restored", wid=wid, title=win.title)
        self.restore = {wid: size for wid, size in self.restore.items() if wid in apps}
        return big

    def place(self, windows):
        """Cards in the order their windows appeared: each bar directly above its window, at the window's width."""
        pairs = pair(windows)
        bars = set(pairs.values())
        apps = {wid: w for wid, w in windows.items() if wid not in bars and not w.title.startswith(BAR_PREFIX)
                and w.w >= MIN_SIZE[0] and w.h >= MIN_SIZE[1]}
        changed = False
        for wid in apps:
            changed |= self.decorate(wid, wid not in pairs)
        for bar in bars:
            changed |= self.decorate(bar, False)
        if changed:
            return pairs, []        # frames change size with their title bars: lay out on the next pass
        big = self.size(windows, pairs, apps)
        cards = [(wid, apps[wid].w, apps[wid].h + (windows[pairs[wid]].h if wid in pairs else 0)) for wid in sorted(apps)
                 if wid not in big]
        spots, overflow = layout(cards, self.screen)
        for wid in big:
            spots[wid] = (0, 0)
        for wid, (x, y) in spots.items():
            if wid in pairs:
                bar = windows[pairs[wid]]
                self.move(bar, x, y, apps[wid].w)
                y += bar.h
            self.move(apps[wid], x, y)
        for wid in big:
            try:
                from Xlib import X
                self.frame_of(wid).configure(stack_mode=X.Above)
                self.x.flush()
            except Exception:  # noqa: BLE001 - raised on the next pass
                pass
        return pairs, overflow

    def paint_backdrop(self):
        """The screen behind the cards: a quiet dark background that says what this screen is, so an empty Agent 屏幕
        view explains itself. Set once per connection; it stays while windows come and go."""
        size = self.screen
        if self.backdrop == size:
            return
        self.backdrop = size
        try:
            from PIL import Image, ImageDraw, ImageFont
            from Xlib import X
        except ImportError:
            run(["xsetroot", "-solid", "#141821"], self.private)
            return
        width, height = size
        k = 2 if height >= 2000 else 1
        image = Image.new("RGB", size, "#141821")
        draw = ImageDraw.Draw(image)
        for i in range(0, height, 4):                          # a faint vertical gradient
            shade = 20 + 10 * i // height
            draw.rectangle((0, i, width, i + 3), fill=(shade, shade + 4, shade + 13))

        def font(size, bold=False):
            name = "/usr/share/fonts/opentype/noto/NotoSansCJK-" + ("Bold" if bold else "Regular") + ".ttc"
            try:
                return ImageFont.truetype(name, size * k, index=2)   # SC
            except OSError:
                return ImageFont.load_default()

        lines = [("Agent 屏幕", font(34, True), "#e5e7eb"),
                 ("OpenCode agent 操作的窗口都在这里，你的桌面和键鼠不受影响", font(15), "#9aa3b2"),
                 ("谁来操作只看窗口上方条上的按钮：「我来操作」= Agent 停手、窗口交给你；「交还 Agent」= 它先看你改了什么，再从当前画面接着做。"
                  "Agent 操作时你在窗口里的点击和按键不会送进去；条上的铺满和 A−/A+ 缩放也会告诉 Agent。",
                  font(13), "#7c8597")]
        y = height - 150 * k
        for text, f, color in lines:
            box = draw.textbbox((0, 0), text, font=f)
            draw.text(((width - (box[2] - box[0])) // 2, y), text, font=f, fill=color)
            y += (box[3] - box[1]) + 14 * k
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
        gc.free()
        pixmap.free()       # the root window keeps its own reference
        d.flush()

    # ---- the one view on the desktop -----------------------------------------------------------------------------
    def view_open(self):
        out = run([self.view, "--status"], self.view_env)
        return bool(out and out.returncode == 0)

    def show(self):
        """Open the Agent screen window without taking the keyboard (the user may be typing elsewhere). It gets a
        systemd scope of its own: the view belongs to the user's desktop session, not to this service."""
        argv = [self.view, "--background"]
        if self.scoped:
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
            windows = self.windows()
            pairs, overflow = self.place(windows)
            self.start_bars(windows, pairs)
            self.shield(windows, pairs)
            self.hints()
        except Exception as error:  # noqa: BLE001 - the private screen restarted: reconnect on the next pass
            self.event("screen_unavailable", error=f"{type(error).__name__}: {error}"[:200])
            self.disconnect()
            return
        agents = {wid: w for wid, w in windows.items() if not w.title.startswith(BAR_PREFIX)
                  and w.w >= MIN_SIZE[0] and w.h >= MIN_SIZE[1]}
        now = time.time()
        if now - self.view_checked >= VIEW_EVERY or (agents and not self.view_was):
            self.view_checked, self.view_was = now, self.view_open()
        is_open = self.view_was
        if is_open:
            self.opened_at = 0.0          # seen open: from now on a closed view means the user closed it
        elif self.opened_at and now - self.opened_at < STARTING:
            is_open = True                # still coming up
        if self.was_open and not is_open and agents:
            self.closed_at = now           # the user closed the view while the agent was working: respect that
            self.event("view_closed_by_user", windows=len(agents))
        new = [wid for wid in agents if wid not in self.known]
        if new and not is_open and now - self.closed_at > REOPEN_AFTER:
            # An agent started showing something: the user sees it without asking (no per-window popups, no focus).
            self.show()
            self.opened_at = now
            is_open = self.view_was = True
        for wid in new:
            self.event("agent_window", wid=wid, title=agents[wid].title, controlled=wid in pairs)
        for wid, bar in pairs.items():
            state = self.card_state(bar)
            if wid in agents and asks_for_help(state, now) and self.helped.get(wid) != state["ts"]:
                self.helped[wid] = state["ts"]
                self.ask_user(agents[wid].title, state.get("reason"), is_open)
                is_open = self.view_was = True
        if overflow and set(overflow) != getattr(self, "overflow", set()):
            self.event("cards_overflow", windows=[agents[w].title for w in overflow if w in agents])
        self.overflow = set(overflow)
        self.known = set(agents)
        self.decor = {wid: on for wid, on in self.decor.items() if wid in windows}
        self.sessions = {wid: session for wid, session in self.sessions.items() if wid in windows}
        self.helped = {wid: ts for wid, ts in self.helped.items() if wid in windows}
        self.held = {wid: mode for wid, mode in self.held.items() if wid in windows}
        self.was_open = is_open

    def close_all(self):
        self.disconnect()   # the view belongs to the user's desktop session; this service never closes it


class Recording:
    """The screen recorder (agent_recorder.py) as a child of this service: started with it, restarted if it dies
    (at most every RESTART seconds), stopped with it."""
    RESTART = 30

    def __init__(self, private, auth, log):
        self.argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("agent_recorder.py")),
                     "--display", private, "--auth", auth or ""]
        self.log, self.proc, self.started = log, None, 0.0

    def keep_alive(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        if time.time() - self.started < self.RESTART:
            return
        if self.proc is not None:
            print(json.dumps({"event": "recorder_exited", "code": self.proc.returncode}), flush=True)
        self.started = time.time()
        try:
            self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=open(self.log, "ab"))
        except OSError as error:
            print(json.dumps({"event": "recorder_failed", "error": str(error)}), flush=True)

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


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--private", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    parser.add_argument("--private-auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    parser.add_argument("--desktop", default=os.environ.get("OPENCODE_DESKTOP_DISPLAY"))
    parser.add_argument("--desktop-auth", default=os.environ.get("OPENCODE_DESKTOP_XAUTHORITY"))
    parser.add_argument("--run-dir", default=str(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                                                 / "opencode-agent-screens"))
    parser.add_argument("--log", default=str(Path.home() / ".local/state/opencode-agent-screens/events.jsonl"))
    parser.add_argument("--view", default=shutil.which("opencode-agent-view") or str(Path.home() / ".local/bin/opencode-agent-view"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-recorder", action="store_true", help="do not record the agent screen (agent_recorder.py)")
    args = parser.parse_args(argv)
    Path(args.log).parent.mkdir(parents=True, exist_ok=True)
    recording = None if args.no_recorder or args.once or os.environ.get("OPENCODE_AGENT_RECORDER") == "0" else \
        Recording(args.private, args.private_auth, str(Path(args.log).with_name("recorder.log")))
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    screens = None
    waiting = False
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
            screens.step()
            if recording:
                recording.keep_alive()
            if args.once:
                break
            time.sleep(POLL)
    finally:
        if screens:
            screens.close_all()
        if recording:
            recording.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
