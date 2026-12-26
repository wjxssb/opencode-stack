#!/usr/bin/env python3
"""Every window of the agent screen as a card of its own: what it is, who holds it, what the agent does in it
(2026-11-24, the user: 「没必要单独出一个agent了，agent能力能拆散 分布到整个侧栏」: the agent screen is taken apart, every
page of the agent's Chrome and every program is a tab of OpenCode's side panel, beside the pages and programs the user
opens there themselves).

Deck watches the screen and keeps the list. It is told by the X server (windows coming, going, renamed, resized, menus
mapped) and looks at a few small files (who holds a card, the agent's step, the stage, Chrome's record of its pages) four
times a second; nothing is built again while nothing changed. screen_feed.py asks it for the list, and waits on it for the
next change. It has two X connections: what it is told arrives on one of its own, so that a program that floods the screen
with changes delays no answer; that one is given up while there is more news than can be read, and the list is made anew
every second then. Where an agent's pointer rests on a nested screen is asked by a thread of its own (Pointers).

A card is one window the tiler (agent_screens.py) puts on the stage. Beside the window itself belong to it the dialogs
that are transient for it and the menus and tooltips its program maps over it: they are in its picture (card_view.py)
and a click in them is a click in the card (card_input.py).

The user's own cards (opened in the panel: card_open.py) have a directory of their own beside the screen settings,
cards/<id>/, with the same files every agent window's control directory has (control_bar.py): control.json starts with
the user holding it, card.json says what it is. The window carries the tags _OPENCODE_CARD and _OPENCODE_CONTROL_DIR,
so the tiler gives it the control bar every window has, and hand-over works on it as on any other. Before it is tagged it
is known by how it was opened (agent_screens.panel_of).
"""
import collections
import fcntl
import os
import re
import select
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import chrome_tabs  # noqa: E402
import desktop_card  # noqa: E402
import device_card  # noqa: E402
import downloads  # noqa: E402
import nested  # noqa: E402
import screen_settings  # noqa: E402
import stage  # noqa: E402
import started_by  # noqa: E402
from agent_screens import (SANDBOX, allowed_control_dir, cards_of, is_panel, membership, open_display, pair, panel_of,  # noqa: E402
                           read_windows, session_of, text_property, window_pid)
from control_bar import ACTING, RECENT, read_json, write_json  # noqa: E402

TICK = 0.25              # how often the files are looked at
GAP = 0.08               # at most one new list in this time, however much changes
MOST_NEWS = 1500         # changes taken in at once; more is a flood: none is asked for then for QUIET seconds, longer each
QUIET = (1.0, 8.0)       # time it happens again (up to the second), and the list is made anew every POLL
POLL = 0.5
CALM = 30.0              # a flood this long ago is forgotten
LOOKS = 0.3              # seconds of one pass spent on looking at the menus that came; what takes longer is a flood, too
PANEL = re.compile(r"panel-[0-9a-f]{8}")
STARTUP = "opencode-"    # a window the panel opened carries its card's id as its startup id, after this
PANEL_WAIT = 60.0        # a card's directory without its window is kept this long after it was opened...
GONE_WAIT = 10.0         # ...and this long after its window closed
POPUP_INPUT = 1.5        # a menu of a program with several windows belongs to the one that was acted in this recently
POPUP_PRESS = 1.0        # ...and while another of its windows is at work, only if it opens this soon after a press...
POPUP_NEAR = 40          # ...and no further than this from where that was
POPUP_WINDOW = 6.0       # a page's own window that opens this soon after the user acted in their page is theirs
RECORDED = 6.0           # Chrome has written down a page's new address by then (three seconds, as a rule)
CAPKIT = re.compile(r" \[\d+x\d+ @[\d.]+x\]$")
SANDBOXED = re.compile(r" · sbx_[0-9a-f]{8}$")         # by which a sandbox's window is found; nothing a person reads on its tab
BROWSER_ACTIVITY = 120.0  # how often the agent Chrome is marked as in use while the user has a page open in it


class Refused(Exception):
    """Not done, and why, in words for the user; `code` for whoever asks."""

    def __init__(self, code, words, **facts):
        super().__init__(words)
        self.code, self.words, self.facts = code, words, facts

    def answer(self):
        return {"ok": False, "code": self.code, "error": self.words, **self.facts}


def root_dir():
    """Where the user's own cards live: beside the screen settings (the live ones, or a test's)."""
    return Path(screen_settings.PATH).with_name("cards")


def is_panel_dir(path):
    """Whether a control directory is one of the user's own cards."""
    try:
        return bool(path) and Path(path).parent.resolve() == root_dir().resolve() and bool(PANEL.fullmatch(Path(path).name))
    except OSError:
        return False


def base_name(title):
    """What a window is called on a tab: without the browser's name, or what capkit and the sandboxes add."""
    return SANDBOXED.sub("", CAPKIT.sub("", chrome_tabs.page_title(title)))


def program_name(title, info):
    label = info.get("program") if isinstance(info.get("program"), str) else None
    if label:
        return label
    head = (info.get("title") if isinstance(info.get("title"), str) else base_name(title)).split(" · ")[0]
    return head or title


VIEWERS = ("blender", "device", "desktop")
_pictures = {}


def drawn_at(card):
    """The size our viewer host last drew its window at (its host.json "drawn"), or None when it does not say (a host of a
    release before 0.9.17)."""
    found = (read_json(Path(card.dir) / "host.json") or {}).get("drawn") if getattr(card, "dir", None) else None
    return tuple(found) if isinstance(found, list) and len(found) == 2 else None


def shown_picture(directory):
    """The picture file a 「Blender 后台」 card shows now (its work.json "picture"), with the sha256 of its bytes: the panel's
    transcript points at the card instead of showing the same picture twice (side-panel audit 2026-12-04 B8). Hashed once per
    file version; None without one."""
    path = (read_json(Path(directory) / "work.json") or {}).get("picture")
    if not isinstance(path, str):
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _pictures:
        import hashlib
        try:
            with open(path, "rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
        except OSError:
            return None
        if len(_pictures) > 64:
            _pictures.clear()
        _pictures[key] = digest
    return {"path": path, "sha256": _pictures[key]}


def viewer(card):
    """Whether a card is one of our own viewer windows (「Blender 后台」, a device, 「整个桌面」: blender_host.py, device_host.py,
    desktop_host.py), not a program anyone operates: it takes the side panel's size like the user's own windows do (side-panel
    audit 2026-12-04 B1), what it shows is drawn for that size. Only the very window our host made counts: the one its
    host.json lists. Not a title, nor a card folder alone: an emulator's own window ("Android Emulator - Pixel:5554") belongs to
    the device's card folder too, and is a program the agent operates (reviewer of PR 88)."""
    if card is None or not getattr(card, "dir", None):
        return False
    kind = "desktop" if card.kind == "desktop" else (card.info or {}).get("kind")
    if kind not in VIEWERS:
        return False
    if kind == "device":
        return device_card.hosted(card)
    return card.wid in (read_json(Path(card.dir) / "host.json").get("windows") or [])


class Card:
    """One window of the agent screen at one moment. Never changed: the next moment is another one."""
    __slots__ = ("id", "kind", "source", "owner", "wid", "frame", "window_frame", "title", "window_title", "program", "url", "url_from",
                 "box", "on_stage", "control", "holder", "acting", "step", "pointer", "dir", "display", "pid",
                 "session", "opener", "extras", "info", "hidden", "bar", "room", "tabs", "picture", "viewer", "loading")

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields.get(name))

    @property
    def size(self):
        return self.box[2], self.box[3]

    @property
    def mode(self):
        return self.control.get("mode") if self.control else "free"

    def public(self):
        record = {"id": self.id, "kind": self.kind, "source": self.source, "owner": self.owner, "title": self.title,
                  "window_title": self.window_title, "xid": self.wid, "box": list(self.box),
                  "size": [self.box[2], self.box[3]], "on_stage": self.on_stage, "holder": self.holder,
                  "acting": self.acting, "program": self.program}
        for name in ("window_frame", "url", "url_from", "step", "pointer", "opener", "session", "picture", "loading"):
            value = getattr(self, name)
            if value is not None:
                record[name] = value
        if self.hidden:
            record["hidden"] = True
        if self.kind == "desktop":
            record.update(permanent=True, view_only=True)
        if self.viewer:
            record["viewer"] = True
        if (self.info or {}).get("front") is True:      # its server says that the user asked to see it
            record["front"] = True
        return record

    def same(self, other):
        return other is not None and all(getattr(self, n) == getattr(other, n) for n in self.__slots__
                                         if n not in ("info",))


class Extra:
    """A dialog or menu that belongs to a card: in its picture, and a click there is a click in the card. `modal`: the window of a dialog
    that is to be answered before anything else of the card."""
    __slots__ = ("wid", "box", "what", "depth", "title", "modal")

    def __init__(self, wid, box, what, depth=24, title=None, modal=None):
        self.wid, self.box, self.what, self.depth, self.title, self.modal = wid, box, what, depth, title, modal

    def __eq__(self, other):
        return isinstance(other, Extra) and (self.wid, self.box, self.what) == (other.wid, other.box, other.what)

    def __hash__(self):
        return hash((self.wid, self.box, self.what))

    def __repr__(self):
        return f"Extra({hex(self.wid)}, {self.box}, {self.what})"


class Popup:
    """A menu, tooltip or other window its program manages itself (override-redirect)."""
    __slots__ = ("wid", "box", "client", "leader", "owner", "depth", "at")

    def __init__(self, wid, box, client, leader, owner, depth, at):
        self.wid, self.box, self.client, self.leader, self.owner, self.depth, self.at = \
            wid, box, client, leader, owner, depth, at


def holder_of(state, info, user_card, now):
    """Who operates a card, from its control.json ({}: it has none, {} or None unreadable)."""
    session = info.get("session") if isinstance(info.get("session"), str) else None
    if state is None:
        return {"who": "nobody", "state": "unknown", "since": None}
    if not state:
        return {"who": "nobody", "state": "free", "since": None, **({"session": session} if session else {})}
    mode, by = state.get("mode", "agent"), str(state.get("by") or "")
    since = state.get("ts") if isinstance(state.get("ts"), (int, float)) else None
    out = {"who": "agent", "state": "agent", "since": since, "by": by}
    if mode == "human":
        out.update(who="user", state="waiting" if by == "agent" and state.get("reason") else "user")
    elif mode == "paused":
        out.update(who="nobody", state="paused")
    elif mode != "agent":
        out.update(who="nobody", state="unknown")
    for key in ("reason", "note", "outcome", "epoch"):
        if state.get(key) is not None:
            out[key] = state[key]
    # The agent the card is (or was, or will again be) with: its session, as its server wrote it down
    session = state.get("session") if isinstance(state.get("session"), str) else session
    if session:
        out["session"] = session
    agent = state.get("agent") if isinstance(state.get("agent"), str) else info.get("agent")
    if isinstance(agent, str):
        out["agent"] = agent
    return out


class Pointers(threading.Thread):
    """Where the agents' pointers rest on their nested screens. Asked by a thread of its own, each screen for a moment only
    (nested.pointer), and one that did not answer not again for a while: the program in it may hold its X server, and the
    list of all windows does not wait for that."""
    REST = 5.0

    def __init__(self, deck):
        super().__init__(daemon=True, name="pointers")
        self.deck, self.wanted, self.at, self.silent, self.more = deck, frozenset(), {}, {}, threading.Event()

    def want(self, displays):
        """The screens an agent acts in right now."""
        self.wanted = frozenset(displays)
        if self.wanted:
            self.more.set()

    def run(self):
        while not self.deck.stopping:
            if not self.wanted:
                self.more.wait()
                self.more.clear()
                continue
            for name in self.wanted:
                if time.monotonic() < self.silent.get(name, 0.0):
                    continue
                try:
                    point = nested.pointer(name)
                except nested.Silent:
                    self.silent[name], point = time.monotonic() + self.REST, None
                if point is not None and point != self.at.get(name):
                    self.at[name] = point
                    self.deck.poke()
            time.sleep(TICK)


class Deck(threading.Thread):
    def __init__(self, display_name, auth):
        super().__init__(daemon=True, name="deck")
        self.display_name, self.auth = display_name, auth
        self.lock = threading.Condition()
        self.cards, self.order = {}, []         # by id; ids in the order the tiler lists them
        self.stamp = int(time.time() * 1000)    # counts up with every new list, and never repeats after a restart
        self.screen = (0, 0)
        self.error = None                       # why the screen cannot be watched now
        self.ready = threading.Event()
        self.stopping = False
        self.watchers = []                      # (card id, callable): called when that card, or what lies over it, changes
        self.on_gone = []                       # callables: called with each card that closed
        self.on_going = []                      # ... before anybody hears that it did
        self.on_new = []                        # ... with each one that came
        self.on_handed = []                     # ... with each card that changed hands
        self.on_nowhere = []                    # ... with each page of the user's whose address is not known
        self.inputs = {}                        # card id -> when the user last acted in it through the feed (monotonic)
        self.hands = {}                         # ... -> when anyone did
        self.agents = {}                        # ... -> when an agent did
        self.presses = {}                       # ... -> (when a button was last pressed in it, where on the screen)
        self.steps = {}                         # ... -> when its agent's last steps began (their clock)
        self.agent_points = {}                  # card id -> {"x", "y", "at"}: where the agent last acted here
        self.told = {}                          # card id -> (the address the page itself told, its window's title then)
        self.loading = {}                       # card id -> "page" | "rest" | None
        self.downloads = downloads.Tracker()    # downloads started/completed while web cards are active
        self.download_list = []
        self.done = {}                          # card id -> what anybody did in the page this feed opened there: {"typed", "pressed"}
        self.ending = set()                     # the user's cards that are being ended: no window of theirs counts any more
        self.selected = None                    # {"card", "at", "by"}: where text was selected last on the outer screen, and whose hand did
        self.wake_r, self.wake_w = os.pipe()
        for fd in (self.wake_r, self.wake_w):
            os.set_blocking(fd, False)
        self.pointers = Pointers(self)
        self.d = self.e = None                  # the connection that asks, and the one that is told
        self.quiet, self.quiet_until, self.flooded_at = QUIET[0], 0.0, -1e9
        self.reset()

    def reset(self):
        self.facts, self.popups, self.pages, self.looked = {}, {}, {}, {}
        self.windows, self.seen_at, self.gone_at, self.frames, self.births = {}, {}, {}, {}, {}
        self.started_by = started_by.Cache()     # whose command opened a window (session_for)
        self.mapped = {}                        # windows their programs manage themselves: when they were mapped
        self.browsers = {}                      # a Chrome's process -> [(window, its page's title, its box), ...]
        self.scanned_since = 0.0
        self.dirty, self.built, self.file_marks, self.watched = True, 0.0, None, set()
        self.active, self.active_since, self.marked_browser = None, 0.0, 0.0     # the window that has the keyboard, since when

    # ---- for the feed's threads ----------------------------------------------------------------------------------
    def poke(self):
        self.dirty = True
        try:
            os.write(self.wake_w, b"x")
        except (BlockingIOError, OSError):
            pass

    def listing(self, since=None, wait=0.0, alive=None):
        """(stamp, screen size, [Card, ...], changed): waiting up to `wait` seconds for a list newer than `since`."""
        deadline = time.monotonic() + max(0.0, min(30.0, wait))
        with self.lock:
            while since == self.stamp and not self.stopping:
                left = deadline - time.monotonic()
                if left <= 0 or (alive is not None and not alive()):
                    return self.stamp, self.screen, [self.cards[i] for i in self.order], False
                self.lock.wait(min(left, 0.5))
            return self.stamp, self.screen, [self.cards[i] for i in self.order], True

    def find(self, card_id):
        """The card, as last seen; Refused when there is none."""
        with self.lock:
            card = self.cards.get(card_id) if isinstance(card_id, str) else None
        if card is None:
            raise Refused("NO_CARD", "没有这个窗口（可能已经关掉了）", card=card_id)
        return card

    def refresh_for_close(self, timeout=1.0):
        """Require a successful scan *begun* after this request, even if its contents did not change."""
        requested = time.monotonic()
        self.poke()
        with self.lock:
            self.lock.wait_for(lambda: self.stopping or self.scanned_since >= requested, timeout)
            return not self.stopping and self.scanned_since >= requested

    def fresh(self, card_id, timeout=0.6):
        """The card in a list built after this call (a change just made is in it)."""
        with self.lock:
            before = self.stamp
            built = self.built
        self.dirty = True
        self.poke()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if self.stamp != before or self.built != built:
                    break
            time.sleep(0.01)
        return self.find(card_id)

    def watch(self, card_id, call):
        entry = (card_id, call)
        with self.lock:
            self.watchers.append(entry)

        def stop():
            with self.lock:
                if entry in self.watchers:
                    self.watchers.remove(entry)
        return stop

    def touch(self, card, by="user", place=None):
        """Somebody is about to act in a card (to press something, to type; a pointer that moves over it does nothing): a
        menu that opens from now on is this one's. Said before the act, for a program may have its menu open before whoever
        acted gets to say so. `place`: where on the screen a button goes down."""
        self.hands[card.id] = time.monotonic()
        if by == "agent":
            self.agents[card.id] = self.hands[card.id]
        if place is not None:
            self.presses[card.id] = (self.hands[card.id], *place)

    def acted(self, card, by="user", point=None, moved=False, done=None):
        """The user (or an agent, through the feed) acted in a card just now; `moved`: only the pointer moved over it. `done`:
        what they may have left in its page ("typed", "pressed"; card_rest.py)."""
        if done and card.id in self.done:
            self.done[card.id].add(done)
        if not moved:
            self.touch(card, by)
        if by == "user" and not moved:
            self.inputs[card.id] = time.monotonic()
        elif by == "agent" and point is not None:
            self.agent_points[card.id] = {"x": round(point[0] / max(1, card.box[2]), 4),
                                          "y": round(point[1] / max(1, card.box[3]), 4), "at": time.time()}
            self.poke()

    def stop(self):
        self.stopping = True
        self.pointers.more.set()
        self.poke()
        with self.lock:
            self.lock.notify_all()

    # ---- the thread ----------------------------------------------------------------------------------------------
    def run(self):
        self.pointers.start()
        while not self.stopping:
            try:
                self.connect()
                self.loop()
            except Exception as error:  # noqa: BLE001 - the screen restarted: connect again
                with self.lock:
                    self.error = f"{type(error).__name__}: {error}"[:200]
                    if self.cards:
                        self.cards, self.order = {}, []
                        self.stamp += 1
                    self.lock.notify_all()
                self.ready.set()
                if not self.stopping:
                    time.sleep(1.0)
            finally:
                for d in (self.d, self.e):
                    if d is not None:
                        nested.close(d)
                self.d = self.e = None
                self.reset()

    def connect(self):
        from Xlib import X
        from Xlib.ext import composite
        self.d, self.atoms = open_display(self.display_name, self.auth)
        self.d.set_error_handler(lambda *_: None)          # a window that closed between two requests
        for name in ("_NET_ACTIVE_WINDOW", "_NET_STARTUP_ID", "WM_WINDOW_ROLE", "WM_STATE", "WM_NAME",
                     "WM_TRANSIENT_FOR", "_NET_SUPPORTING_WM_CHECK", "_OPENCODE_UNSURE"):
            self.atoms[name] = self.d.intern_atom(name)
        # What the list is made from; a window's other properties (the time of the last input in it, its hints) change
        # with every move of the pointer and say nothing
        self.telling = {self.atoms[n] for n in ("_NET_CLIENT_LIST", "_NET_WM_NAME", "WM_NAME", "WM_STATE",
                                                "WM_TRANSIENT_FOR", "_NET_FRAME_EXTENTS", "_OPENCODE_CARD",
                                                "_OPENCODE_CONTROL_DIR")}
        self.root = self.d.screen().root
        self.mask = self.d.display.info.resource_id_mask
        check = self.root.get_full_property(self.atoms["_NET_SUPPORTING_WM_CHECK"], X.AnyPropertyType)
        self.manager = int(check.value[0]) & ~self.mask if check and len(check.value) else None   # the window manager
        try:
            # Every window is drawn off-screen: one under the curtain has its own current picture. The tiler asks for
            # it, too; asked for here as well it holds while the tiler restarts.
            self.d.composite_query_version()
            self.root.composite_redirect_subwindows(composite.RedirectAutomatic)
        except Exception:  # noqa: BLE001 - covered windows are then not drawn; what is on the stage is
            pass
        self.d.sync()
        self.listen()
        self.menus()
        with self.lock:
            self.error = None

    def listen(self):
        """Be told of changes, over a connection of its own: what comes in there is behind no answer, and no answer behind
        it."""
        from Xlib import X
        self.e, _ = open_display(self.display_name, self.auth)
        self.e.set_error_handler(lambda *_: None)
        root = self.e.screen().root
        root.change_attributes(event_mask=X.PropertyChangeMask | X.SubstructureNotifyMask)
        try:
            self.e.xfixes_query_version()
            self.e.xfixes_select_selection_input(root, self.e.intern_atom("PRIMARY"), 1)    # who selected text
        except Exception:  # noqa: BLE001 - no XFixes: what is selected is then not known
            pass
        for wid in self.facts:
            self.follow(wid)
        self.e.sync()

    def follow(self, wid):
        """Be told what changes of a window."""
        from Xlib import X
        if self.e is not None:
            self.e.create_resource_object("window", wid).change_attributes(
                event_mask=X.PropertyChangeMask | X.StructureNotifyMask)
            self.e.flush()

    def loop(self):
        while not self.stopping:
            if self.e is None or not nested.flooded(self.e) and not self.e.pending_events():
                left = TICK
                if self.dirty:
                    left = max(0.0, min(TICK, self.built + GAP - time.monotonic()))
                select.select([*([self.e.fileno()] if self.e is not None else []), self.wake_r], [], [], left)
            try:
                while os.read(self.wake_r, 4096):
                    pass
            except (BlockingIOError, OSError):
                pass
            self.news()
            for _ in range(self.d.pending_events()):      # every keyboard map anybody changes is told to everybody
                self.d.next_event()
            if self.files_changed():
                self.dirty = True
            if self.downloads.poll(any(c.kind == "web" for c in self.cards.values())):
                self.dirty = True
            if self.dirty and time.monotonic() - self.built >= GAP:
                self.dirty = False
                started = time.monotonic()
                self.build()
                with self.lock:
                    self.built, self.scanned_since = time.monotonic(), started
                    self.lock.notify_all()
                self.ready.set()

    def news(self):
        """Take in what the X server told. More than can be taken in at once is not looked at: a program (or a page) changes
        something all the time, and whoever reads all of that gets to nothing else, and uses up the memory."""
        from Xlib import X
        now = time.monotonic()
        if self.e is None:
            if now >= self.quiet_until:
                self.listen()
            if self.e is not None or now - self.built >= POLL:
                self.look_active()
                self.menus()
                self.dirty = True
            return
        count = 0 if nested.flooded(self.e) else self.e.pending_events()
        if not count and not nested.flooded(self.e):
            return
        if not count or count > MOST_NEWS:
            self.deafen(now)
            return
        came = {}                               # menus that came and are still there: each looked at once, however often
        for _ in range(count):                  # it came and went meanwhile
            self.handle(self.e.next_event(), X, came)
        for wid, mapped in came.items():
            if time.monotonic() - now > LOOKS:
                self.deafen(time.monotonic())
                break
            self.popup(wid, mapped)

    def deafen(self, now):
        """Hear no news for a while: there is more of it than can be taken in."""
        nested.close(self.e)
        self.e = None
        self.quiet = min(QUIET[1], self.quiet * 2) if now - self.flooded_at < CALM else QUIET[0]
        self.flooded_at, self.quiet_until = now, now + self.quiet
        self.dirty = True

    def handle(self, event, X, came):
        kind = event.type
        if kind == X.MapNotify:
            if event.override:
                self.mapped[event.window.id] = came[event.window.id] = time.monotonic()
            self.dirty = True
        elif kind in (X.UnmapNotify, X.DestroyNotify):
            wid = event.window.id
            self.mapped.pop(wid, None)
            came.pop(wid, None)
            if self.popups.pop(wid, None) is not None or wid in self.windows:
                self.dirty = True
            if kind == X.DestroyNotify:             # the X server gives its id to another window later
                self.forget_window(wid)
        elif kind == X.ConfigureNotify:
            popup = self.popups.get(event.window.id)
            if popup is not None:
                popup.box = (event.x, event.y, event.width, event.height)
            elif event.window.id in self.mapped:        # mapped before it had a size
                came[event.window.id] = self.mapped[event.window.id]
            self.dirty = True
        elif kind == X.PropertyNotify:
            if event.atom == self.atoms["_NET_ACTIVE_WINDOW"]:
                self.look_active()
            elif event.atom in self.telling:
                self.dirty = True
        elif kind in (X.ReparentNotify, X.CreateNotify):
            self.frames.pop(event.window.id, None)
        elif hasattr(event, "selection") and hasattr(event, "owner"):
            # Text was selected: by the window that has the keyboard, if it is the same program
            card = next((c for c in self.cards.values() if c.wid == self.active), None)
            owner = getattr(event.owner, "id", 0) or 0
            if card is not None and owner & ~self.mask == card.wid & ~self.mask:
                self.selected = {"card": card.id, "at": time.time(), "by": self.hand_in(card)}

    def hand_in(self, card):
        """Whose hand was in a card last: what is selected there is theirs. The agent's own was told as the user's (2026-12-24)."""
        return "agent" if self.agents.get(card.id, -1e9) > self.inputs.get(card.id, -1e9) else "user"

    def forget_window(self, wid):
        for known in (self.facts, self.seen_at, self.births, self.frames):
            known.pop(wid, None)

    def look_active(self):
        from Xlib import X
        value = self.root.get_full_property(self.atoms["_NET_ACTIVE_WINDOW"], X.AnyPropertyType)
        active = int(value.value[0]) if value and len(value.value) else None
        if active != self.active:
            self.active, self.active_since = active, time.monotonic()

    # ---- menus and tooltips --------------------------------------------------------------------------------------
    def menus(self):
        """The menus and tooltips that are there now, when it was not told which came and went."""
        there = {w.id for w in self.root.query_tree().children}
        known, self.popups = self.popups, {}
        self.mapped = {wid: t for wid, t in self.mapped.items() if wid in there}
        for wid in there:
            self.popup(wid, None)
            if wid in self.popups and wid in known:
                self.popups[wid].owner, self.popups[wid].at = known[wid].owner, known[wid].at

    def popup(self, wid, mapped):
        """Take note of a window its program manages itself. Whose it is: the window it says it is transient for; of a
        program with one window, that one; of a program with several (Chrome: every page is a window of the same one,
        and its menus name no owner) the one that was acted in through the feed just before, else the one that has the
        keyboard on the stage and is the user's to use. What an agent's page under the curtain opens on its own belongs
        to nobody then, and no click goes there. While another window of that program is at work, the menu is only said
        to be somebody's when it opened where they pressed a button a moment ago: it may be that other one's."""
        from Xlib import X
        if wid & ~self.mask == self.manager:
            return                          # a frame or menu of the window manager's
        window = self.d.create_resource_object("window", wid)
        try:
            at = window.get_attributes()
            if at.map_state != X.IsViewable or at.win_class == X.InputOnly or not at.override_redirect:
                return
            g = window.get_geometry()
            leader = window.get_wm_transient_for()
        except Exception:  # noqa: BLE001 - gone already
            return
        if g.width < 2 or g.height < 2:
            return
        box, client = (g.x, g.y, g.width, g.height), wid & ~self.mask
        self.popups[wid] = Popup(wid, box, client, leader.id if leader else None,
                                 self.popup_owner(client, box, mapped) if mapped is not None else None, g.depth, mapped)
        self.dirty = True

    def popup_owner(self, client, box, mapped):
        """The window a menu belongs to that says nothing about it, or None when that is not known."""
        mine = [c for c in self.cards.values() if c.wid & ~self.mask == client]
        acted = max(mine, key=lambda c: self.hands.get(c.id, -1e9), default=None)
        if acted is None or mapped - self.hands.get(acted.id, -1e9) >= POPUP_INPUT:
            # input that came over the Agent 屏幕 window
            acted = next((c for c in mine if c.wid == self.active and c.on_stage and c.mode in ("human", "free")), None)
        if acted is None:
            return None
        if any(c is not acted and (c.acting or mapped - self.agents.get(c.id, -1e9) < POPUP_INPUT) for c in mine):
            then, x, y = self.presses.get(acted.id, (-1e9, 0, 0))
            near = (box[0] - POPUP_NEAR, box[1] - POPUP_NEAR, box[2] + 2 * POPUP_NEAR, box[3] + 2 * POPUP_NEAR)
            if mapped - then > POPUP_PRESS or not (near[0] <= x < near[0] + near[2] and near[1] <= y < near[1] + near[3]):
                return None
        return acted.wid

    # ---- files ---------------------------------------------------------------------------------------------------
    def files_changed(self):
        """Whether a file the list is made from changed since the last look (their times and sizes)."""
        marks = []
        for path in self.file_list():
            try:
                st = os.stat(path)
                marks.append((path, st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                marks.append((path, None))
        now = time.time()
        # the moment an agent's step stops being "right now" is a change without a file
        acting = tuple(sorted(c.id for c in self.cards.values() if c.acting))
        ended = any(c.acting and c.step and now - c.step["at"] >= ACTING for c in self.cards.values())
        marks = (tuple(marks), acting)
        changed = marks != self.file_marks or ended
        self.file_marks = marks
        return changed

    def file_list(self):
        paths = [str(stage.state_path())]
        for card in self.cards.values():
            if card.dir:
                paths += [f"{card.dir}/{name}" for name in ("control.json", "activity.json", "card.json")]
        for pages in self.pages.values():
            newest = pages.path
            if newest is not None:
                paths.append(str(newest))
            paths.append(str(pages.profile / "Sessions"))
        return paths

    # ---- what a window is ----------------------------------------------------------------------------------------
    def about_window(self, wid):
        """What stays true of a window: its program's class and process, its startup id, its role."""
        found = self.facts.get(wid)
        if found is not None:
            return found
        w = self.d.create_resource_object("window", wid)
        try:
            cls = w.get_wm_class() or ("", "")
            # Process ownership is needed for safe close even when a session is
            # supplied by a panel or a card manifest. Resolve it on the X thread.
            pid = window_pid(self.d, self.atoms, wid) or self.client_pid(wid)
            startup = self.text(w, "_NET_STARTUP_ID")
            role = self.text(w, "WM_WINDOW_ROLE")
            display = None
            if cls[1] == "Xephyr" or cls[0] == "Xephyr":
                display = self.nested_display(pid)
            self.follow(wid)
        except Exception:  # noqa: BLE001 - gone
            return {"class": ("", ""), "pid": None, "startup": None, "role": None, "display": None, "chrome": False}
        chrome = "chrom" in cls[1].lower() or "chrom" in cls[0].lower()
        found = {"class": cls, "pid": pid, "startup": startup, "role": role, "display": display, "chrome": chrome}
        if chrome or pid:
            self.facts[wid] = found
        return found

    def text(self, w, atom):
        from Xlib import X
        value = w.get_full_property(self.atoms[atom], X.AnyPropertyType)
        if not value or not value.value:
            return None
        raw = value.value.encode("latin-1", "replace") if isinstance(value.value, str) else bytes(value.value)
        return raw.decode("utf-8", "replace").strip("\0") or None

    def client_pid(self, wid):
        """The process a window's connection belongs to (X-Resource): Xephyr does not say it itself."""
        try:
            self.d.res_query_version()
            answer = self.d.res_query_client_ids([{"client": wid, "mask": 2}])
            return next((int(entry.value[0]) for entry in answer.ids if len(entry.value)), None)
        except Exception:  # noqa: BLE001 - no X-Resource
            return None

    @staticmethod
    def nested_display(pid):
        """The display a nested X server serves (":340"), from its command line."""
        try:
            argv = Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except (OSError, ValueError, TypeError):
            return None
        return next((a for a in argv[1:] if re.fullmatch(r":\d+", a)), None) if "Xephyr" in argv[0] else None

    def chrome_pages(self, pid):
        """The pages of the Chrome a window belongs to, from the profile its command line names."""
        pages = self.pages.get(pid)
        if pages is None and pid:
            try:
                line = Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except (OSError, ValueError):
                return None
            found = re.search(r"--user-data-dir=(\S+)", line)
            if not found:
                return None
            profile = re.search(r"--profile-directory=(\S+)", line)
            pages = self.pages[pid] = chrome_tabs.Pages(Path(found.group(1)) / (profile.group(1) if profile else "Default"))
        return pages

    def frame_of(self, wid):
        """The window manager's frame of a window (the root's child that holds it)."""
        frame = self.frames.get(wid)
        if frame is None:
            w = self.d.create_resource_object("window", wid)
            for _ in range(8):
                try:
                    parent = w.query_tree().parent
                except Exception:  # noqa: BLE001 - gone
                    return wid
                if not parent or parent.id in (0, self.root.id):
                    break
                w = parent
            frame = self.frames[wid] = w.id
        return frame

    # ---- the list ------------------------------------------------------------------------------------------------
    def build(self):
        now, mono = time.time(), time.monotonic()
        windows = read_windows(self.d, self.atoms, self.looked)
        for wid, win in windows.items():        # the X server gives the id of a window that closed to a later one
            if wid in self.windows and self.windows[wid].frame != win.frame:
                self.forget_window(wid)
        self.windows = windows
        self.frames = {wid: f for wid, f in self.frames.items() if wid in windows}
        pairs = pair(windows)
        apps = {wid: win for wid, win in cards_of(windows, pairs, self.mask).items() if panel_of(win) not in self.ending}
        state = stage.read_state()
        # Never attach the previous occupant's session, control directory or focus.
        sessions = {c["wid"]: c.get("session") for c in state["cards"]
                    if c["wid"] in apps and stage.matches_window(c, c["wid"], apps[c["wid"]].frame)}
        if state["selected"] not in sessions:
            state["selected"] = None
        order = list(sessions)
        order += sorted((wid for wid in apps if wid not in order), key=lambda w: self.seen_at.get(w, mono))
        g = self.root.get_geometry()
        side = next((w.w for w in windows.values() if is_panel(w)), 0)
        self.browsers = {}
        for wid in order:
            self.seen_at.setdefault(wid, mono)
            facts = self.about_window(wid)
            if facts["chrome"] and not facts["display"]:
                self.browsers.setdefault(facts["pid"], []).append((wid, chrome_tabs.page_title(apps[wid].title), client_box(apps[wid])))
        cards, taken = {}, []
        for wid in order:
            card = self.card(wid, apps[wid], windows, pairs, sessions, state, now)
            if card.id in cards:
                card.id = f"{card.id}-{wid:x}"
            # Where on the screen a point of it can be reached: the stage, below its bar
            card.room = (side, windows[pairs[wid]].h if wid in pairs else 0, g.width, g.height)
            cards[card.id] = card
            taken.append(card.id)
        self.give_extras(cards, windows, apps)
        self.seen_at = {wid: t for wid, t in self.seen_at.items() if wid in apps}
        self.pages = {pid: pages for pid, pages in self.pages.items()
                      if any(self.facts.get(wid, {}).get("pid") == pid for wid in apps)}
        self.pointers.want(c.display for c in cards.values() if c.acting and c.display and c.source != "panel")
        if self.active is None:
            self.look_active()
        self.adopt(cards, windows, now, mono)
        self.publish(cards, taken, (g.width, g.height))
        self.tidy(cards, now, mono)
        for card in cards.values():
            if card.kind == "web" and card.owner == "user" and card.url is None:
                for call in self.on_nowhere:
                    call(card)

    def card(self, wid, win, windows, pairs, sessions, state, now):
        facts = self.about_window(wid)
        box = client_box(win)
        directory = allowed_control_dir(win.control) if win.control else None
        own = panel_of(win)
        if directory is None and own:           # the user's, and not tagged yet
            directory = self.own_dir(own, win, facts)
        if directory is None and sessions.get(wid) and not is_panel_dir(sessions[wid]):     # (the tiler's word may be about
            directory = Path(sessions[wid])                                                  # the window that had the id before)
        if directory is None and wid in pairs:
            directory = session_of(window_pid(self.d, self.atoms, pairs[wid]))
        if directory is None and not own:       # an emulator's own window: its device's card (the session, the agent's steps)
            serial = device_card.serial_of_window(win.title)
            if serial and device_card.dir_for(serial).is_dir():
                directory = device_card.dir_for(serial)
        info = (read_json(directory / "card.json") if directory else None) or {}
        control = read_json(directory / "control.json") if directory else {}
        activity = (read_json(directory / "activity.json") if directory else None) or {}
        panel = is_panel_dir(directory)
        sandbox = SANDBOX.search(win.title)
        if panel:
            kind = info.get("kind") if info.get("kind") in ("web", "desktop") else "app"
            source = "panel"
        elif info.get("kind") == "chrome" or (facts["chrome"] and not facts["display"]):
            kind, source = "web", "chrome"
        elif info.get("kind") == "sandbox" or sandbox:
            kind, source = "app", "sandbox"
        elif CAPKIT.search(win.title):
            kind, source = "app", "capability"
        else:
            kind, source = "app", "window"
        ident = directory.name if panel else win.card or (sandbox.group(0) if sandbox else None)
        if ident is None:           # a window without a name of its own: its X id, and whose it is (ids are used again)
            born = self.births.setdefault(wid, int(now))
            ident = f"win-{wid:x}-{facts['pid'] or born}"
        step, acting = None, False
        ts = activity.get("ts")
        if kind == "desktop":
            # The agent's step on the user's desktop (desktop_host.py writes it from the desktop tool's rows): shown while
            # it lasts and a moment after; nobody holds this card but the user, so acting is the step's own word.
            running = activity.get("running") is True
            if activity.get("op") and isinstance(ts, (int, float)) and (running or now - ts < desktop_card.DONE_SHOWN):
                step, acting = {"text": str(activity["op"])[:120], "at": ts}, running
        elif activity.get("op") and isinstance(ts, (int, float)) and (now - ts < RECENT or activity.get("lasts") is True):
            # lasts: how the program is until the agent's next step (it stands still while the agent thinks): said for as long as it is so
            # and nobody is at work in it meanwhile, so a click of the user's takes it at once
            lasts = activity.get("lasts") is True and (control or {}).get("mode", "agent") == "agent"
            step = {"text": str(activity["op"])[:120], "at": ts, **({"lasts": True} if lasts else {})}
            acting = (control or {}).get("mode", "agent") == "agent" and now - ts < ACTING and not lasts
            steps = self.steps.setdefault(ident, collections.deque(maxlen=4))
            if ts not in steps:
                steps.append(ts)
        url = url_from = tabs = None
        if kind == "web":
            url, url_from, tabs = self.address_of(ident, wid, win, box, info, facts["pid"], now)
        title = chrome_tabs.page_title(win.title) if kind == "web" else base_name(win.title)
        if ((panel and kind in ("app", "desktop")) or info.get("kind") in ("device", "blender")) and isinstance(info.get("title"), str):
            title = info["title"]           # what the card is called, not its window's title with the card id in it
        card = Card(id=ident, kind=kind, source=source, owner="user" if panel else "agent", wid=wid,
                    frame=self.frame_of(wid), window_frame=win.frame, title=title, window_title=win.title,
                    program={"name": "Google Chrome" if kind == "web" else program_name(win.title, info),
                             **({"id": info["app"]} if isinstance(info.get("app"), str) else {})},
                    url=url, url_from=url_from, box=box, on_stage=state["selected"] == wid, control=control or {},
                    holder=holder_of(control, info, panel, now), acting=acting, step=step, dir=str(directory) if directory
                    else None, display=info.get("display") if panel and isinstance(info.get("display"), str)
                    else facts["display"], pid=facts["pid"], session=self.session_for(info, panel, facts, wid), opener=info.get("opener") if isinstance(
                            info.get("opener"), str) else None, extras=(), info=info,
                    hidden=self.iconic(wid), bar=pairs.get(wid), tabs=tabs,
                    picture=None, loading=self.loading.get(ident))
        # Found at each pass and compared with the last one (same()): a host that said its window after the pass that first
        # saw it makes the card a viewer at the next pass, and the change is told (reviewer of PR 88).
        card.viewer = viewer(card)
        if info.get("kind") == "blender" and directory and card.viewer:
            card.picture = shown_picture(directory)
        point = self.agent_points.get(ident)
        if card.display and source != "panel" and card.holder["who"] == "agent" and step:
            inside = self.pointers.at.get(card.display)
            point = {**inside, "at": step["at"]} if inside else point
        card.pointer = point
        return card

    def session_for(self, info, panel, facts, wid):
        """The session a card belongs to: what its card.json says; else, for a window a program opened on the agent screen
        by itself (an agent's shell command started it: no panel, no card.json), the session of that command, from the
        program's environment (started_by.py). Without it no session's panel would show the window (2026-11-29)."""
        if isinstance(info.get("session"), str):
            return info["session"]
        if panel:
            return None
        return self.started_by(facts["pid"])

    def own_dir(self, ident, win, facts):
        """The directory of a window that was opened as one of the user's and is not tagged yet. A page's window that came
        after it was given up (Chrome started for a minute) is the user's all the same."""
        directory = root_dir() / ident
        if not directory.is_dir() and facts["chrome"]:
            make_card_dir(ident, {"kind": "web", "title": chrome_tabs.page_title(win.title)})
        return directory if directory.is_dir() else None

    def address_of(self, ident, wid, win, box, info, pid, now):
        """(the address of the page a Chrome window shows, who says so, how many tabs the window has), each None when it is
        not known. What was asked for (open_web, navigate) counts for a moment, and then only while Chrome's record shows
        it in a window: where the page went since nobody else says."""
        asked = info.get("url") if isinstance(info.get("url"), str) else None
        page = self.page_of(pid, wid, win, box, asked)
        told = self.told.get(ident)
        if told and told[1] != win.title:           # another page, as far as anybody knows
            told = None
        tabs = page["of"] if page and page["only"] else None
        since = max((info[k] for k in ("opened", "shown", "asked") if isinstance(info.get(k), (int, float))), default=0)
        if page and page["by"] == "place" and self.chrome_pages(pid).written < since:
            page = None         # what was at that place before this window came: Chrome has not written anything down since
        if page and (page["by"] == "title" or not told):
            return page["url"], "browser", tabs
        if told:
            return told[0], "accessibility", tabs
        return (asked, "asked", tabs) if asked and now - since < RECORDED else (None, None, tabs)

    def iconic(self, wid):
        from Xlib import X
        try:
            value = self.d.create_resource_object("window", wid).get_full_property(self.atoms["WM_STATE"], X.AnyPropertyType)
            return bool(value and len(value.value) and value.value[0] == 3)
        except Exception:  # noqa: BLE001
            return False

    def page_of(self, pid, wid, win, box, asked):
        pages = self.chrome_pages(pid)
        if pages is None:
            return None
        try:
            return chrome_tabs.shown_page(pages.windows(), chrome_tabs.page_title(win.title), (box[2], box[3]), asked, box,
                                          [(title, at) for other, title, at in self.browsers.get(pid, ()) if other != wid])
        except Exception:  # noqa: BLE001 - Chrome writes it another way: the address is then not known
            return None

    def give_extras(self, cards, windows, apps):
        """Dialogs and menus, each with the card it belongs to."""
        by_wid = {c.wid: c for c in cards.values()}
        leaders = {wid: win.leader for wid, win in windows.items() if win.leader and wid not in apps}
        found = {c.id: [] for c in cards.values()}
        # the small windows that are in a card's picture, as the one calculation of what is a card has them
        # (agent_screens.membership): a dialog of one of them is in that picture too
        joined = membership(windows, pair(windows), self.mask)[1]

        def owner(wid, leader):
            for _ in range(6):
                if leader in by_wid:
                    return by_wid[leader]
                if leader in joined:
                    return by_wid.get(joined[leader])
                if leader is None or leader == wid:
                    return None
                popup = self.popups.get(leader)
                wid, leader = leader, leaders.get(leader) or (popup.leader if popup else None)
            return None
        for wid, win in windows.items():
            if wid in apps or not win.leader:
                continue
            card = owner(wid, win.leader)
            if card is not None:
                found[card.id].append(Extra(self.frame_of(wid), (win.x, win.y, win.w, win.h), "dialog", title=win.title,
                                            modal=wid if "modal" in win.state else None))
        # a small window that is no dialog: in the picture of its X client's one card
        for wid, target in joined.items():
            card, win = by_wid.get(target), windows[wid]
            if card is not None:
                found[card.id].append(Extra(self.frame_of(wid), (win.x, win.y, win.w, win.h), "dialog"))
        clients = {}
        for c in cards.values():
            clients.setdefault(c.wid & ~self.mask, []).append(c)
        for popup in list(self.popups.values()):
            card = owner(popup.wid, popup.leader) if popup.leader else by_wid.get(popup.owner)
            if card is None and popup.leader is None:
                mine = clients.get(popup.client) or []
                card = mine[0] if len(mine) == 1 and popup.owner is None else card
            if card is not None:
                found[card.id].append(Extra(popup.wid, popup.box, "menu", popup.depth))
        for ident, extras in found.items():
            cards[ident].extras = tuple(sorted(extras, key=lambda e: (e.what != "dialog", e.wid)))

    def publish(self, cards, order, screen):
        dl_now = self.downloads.snapshot()
        with self.lock:
            changed = [i for i in cards if not cards[i].same(self.cards.get(i))]
            gone = [i for i in self.cards if i not in cards]
            dl_changed = dl_now != self.download_list
            if not changed and not gone and order == self.order and screen == self.screen and not dl_changed:
                return
            closed = [self.cards[i] for i in gone]
            handed = [cards[i] for i in changed if i in self.cards and self.cards[i].mode != cards[i].mode]
            new = [cards[i] for i in changed if i not in self.cards]
            for card in closed:
                for call in self.on_going:
                    call(card)
            self.cards, self.order, self.screen, self.download_list = cards, order, screen, dl_now
            self.stamp += 1
            calls = [call for card_id, call in self.watchers if card_id in changed or card_id in gone]
            self.lock.notify_all()
        for call in calls:
            call()
        for card in handed:
            for call in self.on_handed:
                call(card)
        for card in new:
            for call in self.on_new:
                call(card)
        for card in closed:
            for kept in (self.inputs, self.hands, self.agents, self.presses, self.steps, self.agent_points, self.told, self.loading, self.done):
                kept.pop(card.id, None)
            self.pointers.at.pop(card.display, None)
            for call in self.on_gone:
                call(card)

    # ---- the user's own cards --------------------------------------------------------------------------------------
    def adopt(self, cards, windows, now, mono):
        """A page's own small window (a sign-in, "pop-up" to Chrome) that opened out of a page the user drives is the
        user's, too: an agent's page may not open any. A whole new Chrome window (Ctrl+N) is left alone: it may be one
        an agent has just opened and not tagged yet. When an agent was at work in that Chrome just before, the small window
        may be its page's: it is nobody's then (and marked, so that nothing of it is recorded: it may be the user's)."""
        for card in list(cards.values()):
            win = windows[card.wid]
            if card.owner == "user":
                if not win.control and card.dir:    # known by how it was opened, and late: whoever opened it gave it up
                    tag_window(self.d, card.wid, card.id, card.dir)
                    update_card(card.dir, shown=now, xid=card.wid)
                continue
            if card.kind != "web" or card.dir or win.card or self.about_window(card.wid)["role"] != "pop-up":
                continue
            born = self.seen_at.get(card.wid, mono)
            own = [c for c in cards.values() if c.owner == "user" and c.kind == "web" and c.pid == card.pid]
            # Whoever pressed there, the user or the agent they gave the page to (hands): what "print preview" opened for an agent was
            # nobody's, stood on the agent screen, and neither the panel nor the agent was told of it (2026-12-24).
            opener = max(own, key=lambda c: self.hands.get(c.id, -1e9), default=None)
            if opener is None or not 0 <= born - self.hands.get(opener.id, -1e9) < POPUP_WINDOW:
                continue
            came = now - (mono - born)
            if any(0 <= came + 0.2 - ts < POPUP_WINDOW for c in cards.values() if c.pid == card.pid and c is not opener
                   for ts in self.steps.get(c.id, ())):
                mark_unsure(self.d, card.wid, self.atoms["_OPENCODE_UNSURE"])
                continue
            make_card_dir(new_id(), {"kind": "web", "title": card.title, "opener": opener.id,
                                     **({"session": opener.session} if opener.session else {})}, self.d, card.wid)
            self.dirty = True

    def tidy(self, cards, now, mono):
        """Directories of cards whose window is gone go, too; and the Chrome with a page of the user's is in use."""
        root = root_dir()
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        for name in names:
            if not PANEL.fullmatch(name):
                continue
            if name in cards or name == desktop_card.ID:      # (the desktop card's directory is its keeper's)
                self.gone_at.pop(name, None)
                continue
            path = root / name
            info = read_json(path / "card.json") or {}
            opened = info.get("opened") if isinstance(info.get("opened"), (int, float)) else 0
            if now - opened < PANEL_WAIT and not info.get("shown"):
                continue
            if alive(info.get("host_pid"), info.get("host_start")):
                continue
            if mono - self.gone_at.setdefault(name, mono) >= GONE_WAIT:
                shutil.rmtree(path, ignore_errors=True)
                self.gone_at.pop(name, None)
        self.mark_browser(cards, mono)

    def mark_browser(self, cards, mono):
        """The browser agent ends its Chrome after ten minutes without a call (release_idle_browser); a page the user
        has open in it is use. Marked as every one of its calls marks it."""
        if mono - self.marked_browser < BROWSER_ACTIVITY:
            return
        for card in cards.values():
            if card.owner == "user" and card.kind == "web":
                pages = self.chrome_pages(card.pid)
                mark = pages.profile.parent.parent / "browser-activity" if pages else None
                if mark is not None and mark.exists():
                    self.marked_browser = mono
                    try:
                        os.utime(mark)
                    except OSError:
                        pass
                return


def alive(pid, start):
    """Whether a process recorded by its number and start time still runs."""
    if not isinstance(pid, int) or not isinstance(start, int):
        return False
    return process_start(pid) == start


def process_start(pid):
    """When a process started (its kernel's clock), or None: also of one that ended and only waits to be noticed."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]) if fields[0] not in "ZX" else None
    except (OSError, ValueError, IndexError):
        return None


def new_id():
    return f"panel-{os.urandom(4).hex()}"


def client_box(win):
    """A window's own place and size, without the window manager's decoration."""
    left, right, top, bottom = win.extents
    return win.x + left, win.y + top, max(1, win.w - left - right), max(1, win.h - top - bottom)


def make_card_dir(ident, info, d=None, wid=None):
    """The directory of a card the user opened: theirs from the start (control.json), what it is (card.json). With a
    window: tagged, so that the tiler and the Deck know it."""
    directory = root_dir() / ident
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory.parent, 0o700)
    os.chmod(directory, 0o700)
    now = time.time()
    record = {"card": ident, "owner": f"panel:{ident}", "opened": now, "caps": {"maximize": False, "zoom": False},
              "private": True, **info}
    update_card(directory, **record)
    if not (directory / "control.json").exists():
        write_json(directory / "control.json", {"mode": "human", "by": "human-panel", "ts": now, "epoch": 0})
    if d is not None and wid is not None:
        tag_window(d, wid, ident, directory)
        update_card(directory, shown=now)
    return directory


def tag_window(d, wid, ident, directory):
    w = d.create_resource_object("window", wid)
    utf8 = d.intern_atom("UTF8_STRING")
    w.change_property(d.intern_atom("_OPENCODE_CONTROL_DIR"), utf8, 8, str(directory).encode())
    w.change_property(d.intern_atom("_OPENCODE_CARD"), utf8, 8, ident.encode())
    d.flush()


def mark_unsure(d, wid, atom):
    """A window that may be the user's: agent_recorder.py records nothing of it."""
    w = d.create_resource_object("window", wid)
    if text_property(w, atom) is None:
        w.change_property(atom, d.intern_atom("UTF8_STRING"), 8, b"1")
        d.flush()


def update_card(directory, **changes):
    """Change what card.json says. The feed and a program's host both write it, at the same time when a program opens: one
    of them at a time, or the one's is lost."""
    path = Path(directory) / "card.json"
    lock = os.open(path.with_name("card.json.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read_json(path) or {}
        record.update(changes)
        write_json(path, record)
    finally:
        os.close(lock)
    return record
