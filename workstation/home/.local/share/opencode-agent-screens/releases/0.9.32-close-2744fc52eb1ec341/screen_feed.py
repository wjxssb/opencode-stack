#!/usr/bin/env python3
"""The agent screen (:418) as pictures and input over a local socket, for a view inside the OpenCode terminal
(2026-11-10, the user: put the whole screen into OpenCode's sidebar, enlarge it with a click, shrink it with Esc, "这样就能
同一个窗口", and "远程 ssh 到本机的也能同样使用这个显示").

The OpenCode terminal interface draws pictures itself in terminals that can (kitty graphics, sixel), also through an
SSH login to this machine. Its plugin (tui-plugin/tui.tsx) asks this service for the screen at the size it shows and
sends back what the user does there. The Agent 屏幕 window (x11vnc + TigerVNC) stays as it is.

One request per line (JSON), one answer line (JSON), followed by `bytes` bytes when the answer carries a picture:
  {"op": "hello"}                                       -> {"ok", "version", "screen": [w, h]}
  {"op": "frame", "max": [w, h], "since": n, "wait": s, "quality": q, "view": [w, h]}
        the whole screen scaled to fit max (never enlarged), as JPEG. `since` is the `stamp` of the picture the client
        has: while the screen has not changed since, the answer waits up to `wait` seconds and then says
        {"ok", "changed": false, "stamp"}. Else {"ok", "changed": true, "stamp", "width", "height", "screen", "bytes"}.
        `view` is the size in pixels the client shows the whole screen at (its full view): written to
        terminal-view.json beside the socket, where agent_screens.py reads it. With the resolution set to follow, the
        screen takes that size, so the picture is 1:1 (2026-11-10: the user chose 跟随窗口 while looking at the screen
        in the terminal; with no Agent 屏幕 window to follow the screen stayed 3840x2160, shown at a third of its
        size and slow to read).
  {"op": "pointer", "x", "y", "action": "move" | "down" | "up" | "click" | "scroll", "button": 1, "amount": n}
        in screen pixels; scroll: amount > 0 down, < 0 up
  {"op": "key", "key": "Return" | "a" | "ctrl+c" | ...}  one key or chord, in xdotool's names
  {"op": "text", "text": "..."}                         typed as text
  {"op": "state"}                                       -> {"ok", "stage": stage.json's content}
Input arrives on the screen exactly as the Agent 屏幕 window's does (XTEST): a window the agent holds is shielded from
it, the buttons on the bars and the side panel take it, and the screen journal sees it as the user's.

Single windows ("cards": every page of the agents' Chrome and every program, whoever opened it; 2026-11-24, OpenCode's side
panel). `hello` says {"cards": 1}. A request with a "card" in it, or one of CARD_OPS, is about one. Places are the card's
own pixels (a still's pixels), or fractions of it with "unit": "fraction". What is not done is
{"ok": false, "code", "error": words for the user, ...facts}; the connection stays. The modules say more: cards.py,
card_view.py, card_input.py, card_open.py, card_about.py. A window whose program holds its own X server, or whose X server
stands still, is refused as NOT_RESPONDING where it would have to be asked (input, about, at, close); nobody else waits for
it (nested.py). A request whose numbers or lists make no sense is refused (BAD_REQUEST, or in the error's own words).
The user's press, key, text or paste for a mirror card whose program put its window away in the tray asks the program's
tray icon to show it and is refused, nothing sent: WINDOW_WAS_HIDDEN (it is back now) or WINDOW_HIDDEN (it did not come),
with "outcome" (desktop_tray.show_hidden); a key's release still goes (card_input.mirror_shown).
  {"op": "cards", "since"?: stamp, "wait"?: s, "sessions"?: [ids], "present"?: [ids], "panel"?: {"open", "cards": [ids]}}
                                                        -> {"ok", "changed", "stamp", "screen": [w, h], "cards": [...]};
                                                           "sessions": a side panel shows these (panel_watchers.py);
                                                           "rested"?: [card ids] of the user's that went while nobody looked
                                                           (card_rest.py): their tabs stay, and open them again
        waits while the list is the one of that stamp. A card: {"id", "kind": "web" | "app" | "desktop", "source": "panel" | "chrome" |
        "sandbox" | "capability" | "window", "owner": "user" | "agent", "title", "window_title", "xid", "box", "size",
        "on_stage", "holder": {"who": "agent" | "user" | "nobody", "state": "agent" | "user" | "waiting" | "paused" |
        "free" | "unknown", "since", "by", "session"?, "agent"?, "reason"?, "note"?, "epoch"?}, "acting",
        "program": {"name", "id"?}, "url"?, "url_from"?: "browser" | "accessibility" | "asked", "step"?: {"text", "at"},
        "pointer"?: {"x", "y", "at"}, "session"?, "opener"?, "hidden"?}
  {"op": "card", "card", "max": [w, h], "since"?, "wait"?, "quality"?}
        -> {"ok", "changed", "stamp", "width", "height", "size", "scale", "box", "on_stage", "bytes"} + JPEG: the live view
  {"op": "still", "card", "format"?: "png" | "raw", "box"?: [x, y, w, h], "page"?: true}
        -> {"ok", "still": id, "format", "width", "height", "size", "scale": 1, "box", "title", "url"?, "at", "bytes"} + pixels
  {"op": "pointer", "card", "action": "move" | "down" | "up" | "click" | "scroll" | "drag", "x", "y", "unit"?, "button"?,
   "clicks"?, "amount"?, "dx"?, "modifiers"?: ["ctrl" | "shift" | "alt" | "super"], "to"?: [[x, y], ...], "still"?: id,
   "selector" | "path"?, "of"?: [w, h], "take"?: true, "by"?: "agent"}   -> {"ok", "at", "size"}
        what is named (selector, path: elements(), find()) is pressed where it is then; "of": the size of the window x and y were seen
        in, another by now -> RESIZED, nothing sent
  {"op": "key", "card", "key": "ctrl+shift+Left", "action"?: "tap" | "press" | "release"}, {"op": "text", "card", "text"},
  {"op": "clipboard", "card", "action": "get" | "set", "text"?, "which"?: "primary"}   get -> {"ok", "text", "cut"?: true}
  {"op": "paste", "card", "text", "key"?: "ctrl+v" | "ctrl+shift+v" | "shift+Insert", "primary"?: true, "force"?: true}
        -> {"ok", "key", "terminal", "read", "target"?, "bracketed"?: true | false | "unknown", "shell"?: [...], "note"?}
        the clipboard becomes exactly text and the paste key goes in, nothing changing it in between (card_paste.py)
  {"op": "stage", "card"}
  {"op": "open_web", "url", "width"?, "height"?, "session"?}, {"op": "open_app", "desktop_id" | "argv", "files"?, "title"?,
   "width"?, "height"?, "scale"?, "sound"?: "private" | "user" | "none", "cwd"?, "session"?, "again"?}
                                                        -> {"ok", "card": {...}}; the user's from the start
  {"op": "resize", "card", "width", "height"}           -> {"ok", "size", "asked", "exact"}; only the user's own
  {"op": "close", "card", "force"?}                     -> {"ok", "closed", "ended", "asks"?}; an agent's card too:
                                                           what it shows ends (card_end.py); `ended`: nothing of it runs
  {"op": "navigate", "card", "url"}, {"op": "back" | "forward" | "reload" | "stop", "card"},
  {"op": "zoom", "card", "to": "in" | "out" | "reset" | percent}, {"op": "url", "card"}
  {"op": "hand_over", "card", "session", "note"?, "agent"?}, {"op": "take_over", "card", "reason"?},
  {"op": "control", "card", "mode": "agent" | "human" | "paused", ...}   -> {"ok", "card": {...}}
  {"op": "handover", "card"}                            -> {"ok", "holder", "handover": what went with the last one}
  {"op": "about", "card"}, {"op": "at", "card" | "still", "x", "y", "unit"?},
  {"op": "words" | "elements", "card" | "still", "box"?}  what is in it, and at a place
  {"op": "reading", "card"}                              all that is written in a page, also what does not show: "lines", "shown": [first, last]
  {"op": "find", "card", "named" | "selector"}          what of a page is called so, out of view as well: each with its `path`, by which
  {"op": "bring", "card", "path"}                       it is scrolled into view, and
  {"op": "choose", "card", "path", "name"}              something chosen in it (a page's own list of choices)
  {"op": "leave", "card"}                               the keyboard goes out of the field it is in: a list that is open there shuts

「整个桌面」 (kind "desktop", id panel-de5c0001, "permanent" and "view_only": true): the user's whole desktop with the agent's
step on it (desktop_act) and 停止 (desktop_card.py, desktop_host.py). On the live agent screen it is up only while it is
wanted (0.9.16): in between the list has it "asleep" ("hidden": true, "xid": null, "asleep": true), a request of the
user's about it starts it and waits for it, and {"op": "desktop_stop"} is answered without it. Only its live
view ("card"), "stage", "resize" and "handover" go as for any card; a press (down or click) on 停止, or
  {"op": "watching", "card"}                            -> {"ok", "card"}: a stream of the card runs elsewhere now (say so
                                                         every 2 s while it runs; card_watch.py)
  {"op": "desktop_stop"}                                -> {"ok", "stopped": true, "session", "said"}
asks the desktop tool to stop as the user's own input would (the step stops, what was allowed is taken back). Every other
request about it is refused: VIEW_ONLY (its pointer elsewhere, keys, text, paste, clipboard, stills, words), PERMANENT
(close), NOT_FOR_AGENT (whatever an agent asks).

An Android device an agent's command reaches with adb (device_card.py; asked by the OpenCode plugin server-plugin/ before
the command runs, never by an agent itself):
  {"op": "device", "session", "command"}                -> {"ok", "cards": [card ids], "step"?}
its card in that session's panel (an emulator's own window, else device_host.py's live picture), with the command's step.

An agent's call of the desktop tools (asked by the same plugin before the call runs and after it returned):
  {"op": "desktop_wake", "session", "tool": "desktop_look" | "desktop_act", "wait"?}   -> {"ok", "awake", "waited"}
  {"op": "desktop_done", "session", "tool"}                                            -> {"ok", "awake"}
「整个桌面」 is up before the call goes on, says that the agent is at the desktop and follows it until the call returned.

Which conversations run now (said by the same plugin at every change and every 20 s; panel_open.py, card_rest.py):
  {"op": "turns", "from": "<pid>", "running": ["ses_…"]}                               -> {"ok"}

The socket is in the service's runtime directory (0700, this user only): <run dir>/feed.sock. agent_screens.py starts
this service and keeps it alive.

  screen_feed.py --display :418 --auth <Xauthority> --socket <path>
"""
import argparse
import faulthandler
import io
import json
import os
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import card_input  # noqa: E402
import card_rest  # noqa: E402
import card_watch  # noqa: E402
import panel_watchers  # noqa: E402
import card_view  # noqa: E402
import blender_card  # noqa: E402
import desktop_card  # noqa: E402
import device_card  # noqa: E402
import nested  # noqa: E402
import screen_settings  # noqa: E402
import stage  # noqa: E402
from agent_screens import open_display, read_pixels  # noqa: E402
from card_about import About  # noqa: E402
from card_open import Opener  # noqa: E402
from cards import Deck, Refused, root_dir  # noqa: E402
from Xlib.error import ConnectionClosedError, XError  # noqa: E402

VERSION = 1
CARDS_VERSION = 1        # of the requests about single windows (CARD_OPS, and any request that names a card)
CARD_OPS = ("cards", "card", "still", "clipboard", "paste", "stage", "about", "at", "words", "elements", "reading", "open_web", "open_app",
            "resize", "close", "control", "hand_over", "take_over", "handover", "navigate", "back", "forward", "reload",
            "stop", "zoom", "url", "desktop_stop", "watching", "find", "bring", "choose", "leave")
# Requests that mean someone looks at the card (its pictures, input to it) or says so (watching): card_watch.py
WATCH_OPS = ("card", "still", "watching", "pointer", "key", "text", "paste", "clipboard", "bring", "choose", "leave")
LONGEST = 4 << 20        # bytes of one request
MAX_WAIT = 30.0          # the longest a frame request waits for the screen to change
MIN_SIDE, MAX_SIDE = 64, 4096
VIEW_EVERY = 0.5         # how often a client's view size is written down again while it keeps looking
BUTTONS = {"scroll_up": 4, "scroll_down": 5}


def fitted(size, limit):
    """size scaled to fit limit, keeping its shape; never enlarged."""
    width, height = size
    scale = min(1.0, limit[0] / width, limit[1] / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def clean_limit(value, screen):
    """A client's largest picture size: two sane integers, else the screen's own size."""
    try:
        width, height = int(value[0]), int(value[1])
    except (TypeError, ValueError, IndexError):
        return screen
    return max(MIN_SIDE, min(MAX_SIDE, width)), max(MIN_SIDE, min(MAX_SIDE, height))


class Screen:
    """One client's view of the X screen: its own connection (python-xlib connections are not shared between
    threads), DAMAGE to know when the screen changed, XTEST to put input in."""

    def __init__(self, display_name, auth):
        from Xlib.ext import damage
        self.d, _ = open_display(display_name, auth)
        self.d.set_error_handler(lambda *_: None)
        self.root = self.d.screen().root
        self.d.damage_query_version()
        self.damage = self.root.damage_create(damage.DamageReportNonEmpty)
        self.stamp = 1                       # counts up when the screen changed since the last picture
        self.d.sync()

    def close(self):
        try:
            self.d.close()
        except Exception:  # noqa: BLE001
            pass

    def size(self):
        g = self.root.get_geometry()
        return g.width, g.height

    def changed(self, wait, client=None):
        """Whether the screen changed since the last picture, waiting up to `wait` seconds for it to (or until the
        client went away)."""
        deadline = time.monotonic() + max(0.0, min(MAX_WAIT, wait))
        while True:
            seen = False
            while self.d.pending_events():
                event = self.d.next_event()
                if event.type == self.d.extension_event.DamageNotify:
                    seen = True
            if seen:
                self.d.damage_subtract(self.damage)      # report the next change again
                self.d.flush()
                self.stamp += 1
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            ready, _, _ = select.select([self.d.fileno(), *([client] if client else [])], [], [], min(left, 1.0))
            if client is not None and client in ready and client.interrupted():
                time.sleep(0.02)             # it has sent more already: answered after this one

    def picture(self, limit, quality):
        """The whole screen now, fitted to limit. A screen that changes its size while it is read (the X server
        refuses a rectangle that no longer fits) is read again at its new size."""
        from PIL import Image
        from Xlib.error import XError
        for attempt in range(4):
            width, height = self.size()
            try:
                raw = read_pixels(self.root, 0, 0, width, height)
                if len(raw) == width * height * 4 and (width, height) == self.size():
                    break
            except XError:
                pass
            time.sleep(0.05 * (attempt + 1))
        else:
            raise ValueError("the screen is changing its size")
        image = Image.frombytes("RGB", (width, height), raw, "raw", "BGRX")
        target = fitted((width, height), limit)
        if target != (width, height):
            image = image.resize(target, Image.BILINEAR, reducing_gap=2.0)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=max(30, min(95, int(quality))))
        return out.getvalue(), target, (width, height)

    def pointer(self, request):
        from Xlib import X
        from Xlib.ext import xtest
        width, height = self.size()
        x = max(0, min(width - 1, int(request.get("x", 0))))
        y = max(0, min(height - 1, int(request.get("y", 0))))
        action = request.get("action")
        button = int(request.get("button", 1))
        if button not in (1, 2, 3):
            raise ValueError("button")
        xtest.fake_input(self.d, X.MotionNotify, x=x, y=y)
        if action in ("down", "click"):
            xtest.fake_input(self.d, X.ButtonPress, button)
        if action in ("up", "click"):
            xtest.fake_input(self.d, X.ButtonRelease, button)
        if action == "scroll":
            amount = max(-20, min(20, int(request.get("amount", 1))))
            wheel = BUTTONS["scroll_down"] if amount > 0 else BUTTONS["scroll_up"]
            for _ in range(abs(amount)):
                xtest.fake_input(self.d, X.ButtonPress, wheel)
                xtest.fake_input(self.d, X.ButtonRelease, wheel)
        elif action not in ("move", "down", "up", "click"):
            raise ValueError("action")
        self.d.sync()


class Lines:
    """A client's requests, line by line. Unlike a buffered file it knows whether another one waits, so that a wait for
    the next picture ends when the client asks for something else, or went away."""

    def __init__(self, sock):
        self.sock, self.buffer = sock, b""

    def fileno(self):
        return self.sock.fileno()

    def line(self):
        while b"\n" not in self.buffer:
            if len(self.buffer) > LONGEST:
                raise ConnectionError("a request without an end")
            more = self.sock.recv(65536)
            if not more:
                return b""
            self.buffer += more
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line + b"\n"

    def interrupted(self):
        """Whether the client asks again already, or went away (then: ConnectionError)."""
        if b"\n" in self.buffer:
            return True
        ready, _, _ = select.select([self.sock], [], [], 0)
        if not ready:
            return False
        if not self.sock.recv(1, socket.MSG_PEEK):
            raise ConnectionError("the client went away")
        return True

    def there(self):
        try:
            self.interrupted()
            return True
        except OSError:
            return False


class Handler(socketserver.BaseRequestHandler):
    def setup(self):
        self.lines = Lines(self.request)
        self.screen_, self.view, self.held = None, None, card_input.Held()
        self.server.inputs.helds.add(self.held)

    @property
    def screen(self):
        """This client's eye and hand on the whole screen, made when it first asks for that."""
        if self.screen_ is None:
            self.screen_ = Screen(self.server.display_name, self.server.auth)
        return self.screen_

    @property
    def cards(self):
        """This client's eye on single windows (card_view.py)."""
        if self.view is None:
            self.view = card_view.View(self.server.deck, self.server.display_name, self.server.auth)
        return self.view

    def handle(self):
        first = True
        try:
            while True:
                line = self.lines.line()
                if not line:
                    return
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("not an object")
                    if first and request.get("op") not in (*CARD_OPS, "device", "desktop_wake", "desktop_done", "turns") and "card" not in request:
                        try:
                            self.screen
                        except Exception as error:  # noqa: BLE001 - the screen is not running: the client tries again later
                            self.answer({"ok": False, "error": f"{type(error).__name__}: {error}"[:200]})
                            return
                    first = False
                    self.act(request)
                except Refused as refused:
                    self.answer(refused.answer())
                except nested.Silent:           # its own X server stands still (the program holds it): only this window
                    self.answer(Refused("NOT_RESPONDING", "这个程序没有反应", card=request.get("card")).answer())
                except XError as error:
                    if request.get("card") is not None:     # it closed between two looks at it
                        self.server.deck.poke()
                        self.answer(Refused("CARD_GONE", "这个窗口已经关掉了", card=request.get("card"),
                                            reason=type(error).__name__).answer())
                    else:
                        self.answer({"ok": False, "error": f"{type(error).__name__}: {error}"[:200]})
                except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError, RecursionError,
                        subprocess.SubprocessError) as error:
                    # said in words, and the connection stays: a client that lost it would wait before asking again
                    self.answer({"ok": False, "error": f"{type(error).__name__}: {error}"[:200]})
        except (OSError, ConnectionError, ConnectionClosedError):
            pass                            # the client went away, or the screen did: it connects again

    def finish(self):
        self.held.release()                 # what it held down when it went away
        self.server.inputs.helds.discard(self.held)
        for part in (self.screen_, self.view):
            if part is not None:
                part.close()

    def answer(self, record, payload=b""):
        try:
            line = json.dumps(record, ensure_ascii=False).encode()
        except UnicodeEncodeError:          # half a character in a title or an agent's step: written as its number
            line = json.dumps(record).encode()
        self.request.sendall(line + b"\n" + payload)

    def act(self, request):
        op = request.get("op")
        if op in CARD_OPS or "card" in request:
            self.act_on_card(op, request)
        elif op == "device":
            # An agent command is about to use adb: its devices are shown in that session's panel (device_card.py)
            answer = device_card.handle(request, self.server.opener)
            # An emulator's own window already listed takes its device's card files (session, step) only when the list is
            # built again; nothing on the X server says so, so the list is told (Codex on #69).
            if answer.get("cards"):
                self.server.deck.dirty = True
                self.server.deck.poke()
            self.answer(answer)
        elif op in ("desktop_wake", "desktop_done"):
            # An agent's call of desktop_look / desktop_act is about to run, or returned (the in-sight plugin says so)
            self.answer(desktop_card.feed_tool(self.server, request, op == "desktop_wake"))
        elif op == "turns":
            self.server.rest.turns.say(str(request.get("from"))[:40], request.get("running") if isinstance(request.get("running"), list) else [])
            self.answer({"ok": True})
        elif op == "hello":
            self.answer({"ok": True, "version": VERSION, "screen": list(self.screen.size()), "cards": CARDS_VERSION})
        elif op == "frame":
            screen = self.screen
            if request.get("view") is not None:
                self.server.viewed(clean_limit(request["view"], screen.size()))
            since = request.get("since")
            wait = float(request.get("wait", 0) or 0)
            if since == screen.stamp and not screen.changed(wait, self.lines):
                self.answer({"ok": True, "changed": False, "stamp": screen.stamp})
                return
            screen.changed(0)               # what is drawn up to now is in this picture
            data, size, whole = screen.picture(clean_limit(request.get("max"), screen.size()), request.get("quality", 70))
            self.answer({"ok": True, "changed": True, "stamp": screen.stamp, "width": size[0], "height": size[1],
                         "screen": list(whole), "bytes": len(data)}, data)
        elif op == "pointer":
            self.screen.pointer(request)
            self.answer({"ok": True})
        elif op in ("key", "text"):
            self.server.inputs.whole_keyboard(request)
            self.answer({"ok": True})
        elif op == "state":
            self.answer({"ok": True, "stage": stage.read_state()})
        else:
            raise ValueError(f"unknown op {op!r}")

    def watching(self, op, card, request):
        """Someone looks at this card (card_watch.py): its host copies pixels while so. A picture asked of a card whose host
        only refreshes now and then (a mirror, 「整个桌面」) waits, when its last fresh picture is old, for one the host draws
        after the request (card_watch.await_fresh, up to FIRST_MAX); 'watching' (a stream of it runs elsewhere, the
        OpenCode Watch's live view) only says so."""
        if card is None or not getattr(card, "dir", None):
            if op == "watching":
                raise Refused("NO_CARD", "没有这个窗口", card=request.get("card"))
            return
        # a device card's host streams only while watched too (stills every 30 s otherwise; Codex on #70)
        throttled = drawn_now_and_then(card)
        asked = time.time()
        before = card_watch.watched(card.dir, asked)
        card_watch.mark(card.dir)
        # Input tied to a still that could act on what it lands on (not a release, nor a move with no button held here:
        # letting go is never held back, or a key or button would stay down; a move with a button down is a drag).
        dragging = any(kind == "button" and ident == card.id and which in self.held.buttons.get(hands, ())
                       for (hands, kind, which), (ident, _) in list(self.held.whose.items()))   # down now, in this card
        letting_go = (op == "pointer" and (request.get("action", "move") == "up"
                                           or request.get("action", "move") == "move" and not dragging)) or \
            (op == "key" and request.get("action") == "release")
        checked = (
            op in ("pointer", "key", "text", "paste")
            and (request.get("still") is not None or request.get("to_still") is not None)
            and not letting_go
        )
        if throttled and (op in ("card", "still") or checked):
            # Its host may have drawn nothing for a while: the picture given out, and the picture input tied to a still
            # is checked against before it goes in (refused when the window changed there: CHANGED), is one drawn after
            # this request when nobody watched until now (the host notices the mark within a quarter second;
            # card_watch.await_fresh). Such input is never checked against a picture that could not be renewed: refused.
            # Input without a still goes to the window itself, as before (a window away in the tray is the host's to
            # bring back or explain).
            # Input checked against a still always waits for a capture begun after it (a watch mark is no proof the host
            # drew since: 'watching' may have come a moment before); a picture, when nobody watched until now.
            fresh = card_watch.await_fresh(card.dir, asked, strict=checked or not before)
            if not fresh and checked:
                self.held.let_go_of(card)          # nothing stays down in it (a drag refused half way comes up)
                raise Refused("NOT_FRESH", "这个窗口的画面没能刷新，和定格的画面对不上，什么也没有送进去：稍后再试", card=card.id)
        if op == "watching":
            self.answer({"ok": True, "card": card.id})

    def act_on_card(self, op, request):
        server = self.server
        self.held.heard = time.monotonic()
        if op == "desktop_stop" and request.get("card") is None:
            request = {**request, "card": desktop_card.ID}
        server.rest.seen(request.get("card"), "agent" if request.get("by") == "agent" else "user")
        if op not in ("cards", "open_web", "open_app") and isinstance(request.get("card"), str):
            # 「整个桌面」: a view and a stop, never a way into the user's desktop (desktop_card.guard)
            with server.deck.lock:
                card = server.deck.cards.get(request["card"])
            if card is None and request["card"] == desktop_card.ID and getattr(server.keeper, "on_demand", False):
                # asleep (it comes up on demand): never woken by an agent; stopped without it; the user's look wakes it
                if request.get("by") == "agent":
                    raise Refused("NOT_FOR_AGENT", desktop_card.NOT_FOR_AGENT, card=desktop_card.ID)
                if op == "desktop_stop":
                    self.answer(desktop_card.stop_answer(None))
                    return
                if op == "close":
                    raise Refused("PERMANENT", "「整个桌面」一直在这里，不能关", card=desktop_card.ID)
                card = server.keeper.wake(server.deck)
                if card is None:
                    raise Refused("NO_CARD", "「整个桌面」没能打开（没有可以显示的桌面，或它的窗口没有起来），稍后再试", card=desktop_card.ID)
            if desktop_card.is_desktop(card):
                answer = desktop_card.guard(op, request, card, Refused)
                if answer is not None:
                    self.answer(answer)
                    return
            elif op == "desktop_stop":
                raise Refused("NO_CARD", "「整个桌面」现在不在", card=request["card"])
            if op in WATCH_OPS:
                self.watching(op, card, request)
                if op == "watching":
                    return
        if op == "cards":
            # A side panel asks: the sessions it shows are in sight there (panel_watchers.py); `present` tells which
            # sessions have an OpenCode window open even while its panel is closed.
            if isinstance(request.get("sessions"), list):
                try:
                    # it asks again when this long poll ends (a first ask, with no stamp, is answered at once)
                    panel_watchers.note(request["sessions"][:64],
                                        wait=request.get("wait") if request.get("since") is not None else 0,
                                        present=request["present"][:64] if isinstance(request.get("present"), list) else None)
                except (OSError, TypeError, ValueError):
                    pass
                server.rest.panels.begin(self, request["sessions"], request["present"] if isinstance(request.get("present"), list) else None,
                                         request.get("panel"))
            try:
                server.deck.ready.wait(3.0)
                stamp, screen, cards, changed = server.deck.listing(request.get("since"), float(request.get("wait", 0) or 0),
                                                                    self.lines.there)
            finally:
                if isinstance(request.get("sessions"), list):
                    server.rest.panels.end(self)
            if server.deck.error and not cards:
                raise Refused("NO_SCREEN", "Agent 屏幕没有在运行", reason=server.deck.error)
            listed = [c.public() for c in cards]
            if getattr(server.keeper, "on_demand", False) and not any(c.id == desktop_card.ID for c in cards):
                listed.append(desktop_card.asleep_record())        # asleep: the user's tab stays, and opening it wakes it
            rested = server.rest.listed() if changed else []
            dl = list(server.deck.download_list) if changed else []
            self.answer({"ok": True, "changed": changed, "stamp": stamp,
                         **({"screen": list(screen), "cards": listed, **({"downloads": dl} if dl else {})} if changed else {}),
                         **({"rested": rested} if rested else {})})
        elif op == "card":
            limit = clean_limit(request.get("max"), (MAX_SIDE, MAX_SIDE))
            # A request that waits for a change keeps its card watched while it waits (card_watch.py: a mark lasts 5 s).
            done = threading.Event()
            with server.deck.lock:
                watched_card = server.deck.cards.get(request.get("card"))
            if watched_card is not None and getattr(watched_card, "dir", None) and float(request.get("wait", 0) or 0) > 0:
                def keep():
                    while not done.wait(2.0):
                        card_watch.mark(watched_card.dir)
                threading.Thread(target=keep, daemon=True, name="watching").start()
            try:
                record, data = self.cards.frame(request.get("card"), request.get("since"), float(request.get("wait", 0) or 0),
                                                limit, request.get("quality", 90), self.lines)
            finally:
                done.set()
            self.answer(record, data)
        elif op == "still":
            self.still(request)
        elif op == "pointer":
            self.answer(server.inputs.pointer(request, self.held))
        elif op in ("key", "text"):
            self.answer(server.inputs.keyboard(request, self.held))
        elif op in ("bring", "choose", "leave"):
            self.answer(server.inputs.part(request))
        elif op == "clipboard":
            self.answer(server.inputs.clipboard(request))
        elif op == "paste":
            self.answer(server.inputs.paste(request, self.held))
        elif op == "stage":
            card = server.deck.find(request.get("card"))
            server.inputs.ask_stage(card, "agent" if request.get("by") == "agent" else "user", again=0.0)
            self.answer({"ok": True, "on_stage": card.on_stage})
        elif op == "about":
            self.answer(server.about.about(request))
        elif op == "at":
            self.answer(server.about.at(request))
        elif op == "words":
            self.answer(server.about.words(request))
        elif op == "reading":
            self.answer(server.about.reading(request))
        elif op == "elements":
            self.answer(server.about.elements(request))
        elif op == "find":
            self.answer(server.about.find(request))
        elif op == "handover":              # what went with the last hand-over
            card = server.deck.find(request.get("card"))
            told = stage.read_json(Path(card.dir) / "handover.json") if card.dir else {}
            self.answer({"ok": True, "card": card.id, "holder": card.holder, "handover": told or None})
        elif op in ("open_web", "open_app", "resize", "close", "control", "hand_over", "take_over"):
            self.answer(getattr(server.opener, op)(request))
        elif op in ("navigate", "back", "forward", "reload", "stop", "zoom"):
            self.answer(server.opener.page(request, self.held))
        elif op == "url":
            card = server.deck.fresh(request.get("card"))
            if card.kind != "web":
                raise Refused("NOT_A_PAGE", "这个窗口不是网页", card=card.id)
            self.answer({"ok": True, "url": card.url, "from": card.url_from, "title": card.title})
        else:
            raise ValueError(f"unknown op {op!r}")

    def still(self, request):
        """The window's own pixels, lossless, at its own size. Kept under an id for places on it."""
        card, image = self.cards.raw(request.get("card"))
        form = request.get("format") if request.get("format") in ("png", "raw") else "png"
        page, moving = None, False
        for _ in range(3 if request.get("page") else 0):      # what is on it, element by element, from the same moment
            page = self.server.about.snapshot(card)
            card, again = self.cards.raw(card.id)
            moving = not card_view.alike(image, again)
            if not moving:
                break
            image = again
        box = request.get("box")                # a part of it, cut out at its own resolution
        if box is not None:
            rect = card_view.clip(tuple(int(v) for v in box), image.size)
            if rect is None:
                raise Refused("OUTSIDE", "这个位置不在窗口里", size=list(image.size))
            part = image.crop((rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]))
        else:
            rect, part = (0, 0, *image.size), image
        data = card_view.lossless(part, form)
        still = self.server.stills.keep(card, image, data if form == "png" and part is image else None, page)
        self.answer({"ok": True, "still": still.id, "card": card.id, "format": form, "width": part.width,
                     "height": part.height, "size": list(image.size), "scale": 1, "box": list(rect), "title": card.title,
                     **({"url": card.url} if card.url else {}), **({"moving": True} if moving else {}),
                     "at": still.at, "bytes": len(data)}, data)


def drawn_now_and_then(card):
    """Whether a card's picture is drawn by a host that copies pixels only while somebody looks (card_watch.py)."""
    return desktop_card.is_desktop(card) or bool((card.info or {}).get("mirror")) or device_card.hosted(card)


def renewed(card, since, within=card_watch.FIRST_MAX):
    """Whether what a card shows now was drawn after `since`, waiting `within` seconds at most: of a card whose host draws now
    and then, once it drew again (it is watched: a drag's end is looked at right before it is let go); of any other, always."""
    if not drawn_now_and_then(card) or not getattr(card, "dir", None):
        return True
    card_watch.mark(card.dir)
    return card_watch.await_fresh(card.dir, since, strict=True, within=within)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    view_file, view_written = None, 0.0

    def look(self, card):
        """A window's own pixels now, for whoever has no eye of their own (a place on a still is compared)."""
        view = card_view.View(self.deck, self.display_name, self.auth)
        try:
            return view.raw(card.id)[1]
        finally:
            view.close()

    def viewed(self, size):
        """A client shows the whole screen at this size now (its full view): for agent_screens.py's follow()."""
        now = time.time()
        if self.view_file is None or now - self.view_written < VIEW_EVERY:
            return
        self.view_written = now
        try:
            stage.write_json(self.view_file, {"size": list(size), "ts": now})
        except OSError:
            pass


def serve(display_name, auth, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.exists() or path.is_symlink():
        path.unlink()                       # a socket left by a service that was killed
    before = os.umask(0o177)
    try:
        server = Server(str(path), Handler)
    finally:
        os.umask(before)
    import proxy_pointer
    for root in {root_dir(), device_card.root_dir()}:
        proxy_pointer.publish_feed(root)
    server.display_name, server.auth = display_name, auth
    server.view_file = path.with_name("terminal-view.json")
    server.stills = card_view.Stills()
    server.deck = Deck(display_name, auth)
    server.about = About(server.deck, server.stills, display_name, auth)
    server.inputs = card_input.Inputs(server.deck, display_name, auth, server.stills, server.about, ledger_dir=path.parent)
    server.opener = Opener(server.deck, server.inputs, display_name, auth)
    server.opener.about = server.about
    server.inputs.resizer = lambda card, width, height, hold=None: server.opener.resize_card(card, (width, height), hold=hold)
    server.inputs.look, server.inputs.taker, server.about.eye = server.look, server.opener.take, server.look
    server.inputs.renewed = renewed
    server.deck.on_gone += [server.about.forget, server.inputs.forget]
    server.deck.on_handed.append(server.inputs.handed)      # by the bar's button, too: what was held down there comes up
    server.deck.on_new.append(server.about.meet)
    server.deck.on_nowhere.append(server.about.wonder)
    server.rest = card_rest.Rest(server.deck, server.opener, server.inputs, server.about, path.with_name("rested.json"))
    server.deck.on_going.append(server.rest.gone)
    server.inputs.begin()
    threading.Thread(target=server.inputs.tiring, daemon=True).start()
    server.deck.start()
    server.keeper = (desktop_card.Keeper(server.opener, on_demand=desktop_card.on_demand())
                     if desktop_card.enabled(display_name) else None)
    if server.keeper is not None:
        server.keeper.start()
    server.devices = device_card.Janitor(server.opener)     # "show touches" back on devices nothing shows any more
    server.devices.start()
    server.blender = blender_card.Watcher(server.opener)    # Blender's background work, a card of its session
    server.blender.start()
    server.rest.start()                                     # what the user opened and nobody looks at any more
    return server


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--display", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    ap.add_argument("--auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    ap.add_argument("--socket", default=str(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                                            / "opencode-agent-screens" / "feed.sock"))
    a = ap.parse_args(argv)
    if a.display != ap.get_default("display"):
        # A feed on another X server (a test's) has nothing to do with the user's stage and cards; agent_screens.py
        # says where its are when it starts one (keep_apart)
        os.environ.setdefault("OPENCODE_AGENT_SCREEN_SETTINGS", str(Path(a.socket).with_name("screen.json")))
        screen_settings.PATH = Path(os.environ["OPENCODE_AGENT_SCREEN_SETTINGS"])
    server = serve(a.display, a.auth, a.socket)
    faulthandler.register(signal.SIGUSR1)               # kill -USR1: where every thread is, in the log
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.devices.stop()
        server.blender.stop()
        server.rest.stop()
        if server.keeper is not None:
            server.keeper.stop()            # (its host stays: the next feed finds it running and keeps it)
        server.inputs.end()                 # an X server keeps down what a client that went away held down
        server.deck.stop()
        server.server_close()
        try:
            os.unlink(a.socket)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
