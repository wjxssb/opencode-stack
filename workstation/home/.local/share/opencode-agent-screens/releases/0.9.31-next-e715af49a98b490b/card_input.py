#!/usr/bin/env python3
"""The user's hand in one window of the agent screen, from OpenCode's side panel: pointer, wheel, buttons with
modifiers, keys, text in any script, the clipboard. Whatever is sent reaches that window and no other.

Two ways, by what the window is:
  a program in a screen of its own (Xephyr: every program the user opens, the sandboxes, the capability kernel's): it
      has its own X server, so its pointer and keyboard are no one else's; input goes straight in. Only there can text
      in any script be typed: a nested server has its own keyboard map, so a character typed on the outer screen with
      a borrowed key arrives as another one or as nothing.
  a window on the agent screen itself (a page of the agent's Chrome): its input arrives through the screen's one
      pointer and keyboard (XTEST), as from the Agent 屏幕 window. The card is put on the stage first; then, with the X
      server held so that nothing can move in between, what lies at the point (or what has the keyboard) is looked at,
      and only if it is the card, a dialog or a menu of it, the event is sent. Else it is refused and said why.

Who may act follows the card's control.json: the user while they hold it or nobody's is said to (a page without a bar),
an agent (by: "agent") only while the agent holds it. It is asked again right before every press and every few characters,
with the hands in hand; whoever changes it takes the hands first (changing), so nothing that was on its way arrives in the
window of somebody else, and what the one who had it held down comes up. The shield the tiler lays over a card the agent
holds keeps the user's input off; a refused click lights up 「我来操作」 on the card's bar (hint.json), as a click on the
shield does. A program's own screen may stand still (nested.py): that window's input is refused then, and nobody else's.

Places are in the card's own pixels, or in fractions of it (unit: "fraction"). A place on a still (still: its id) is
acted on only while the window shows the same thing there; a window of the user's that has another size by now takes
the still's size first, and its own again afterwards.
"""
import contextlib
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import proxy_pointer  # noqa: E402
import card_paste  # noqa: E402
import card_view  # noqa: E402
import nested  # noqa: E402
import stage  # noqa: E402
from agent_screens import open_display  # noqa: E402
from card_about import MOST_SELECTED, selected_text  # noqa: E402
import desktop_tray  # noqa: E402
import device_card  # noqa: E402
from cards import Refused  # noqa: E402
from control_bar import ACTING, read_json  # noqa: E402

MODIFIERS = {"ctrl": "Control_L", "control": "Control_L", "shift": "Shift_L", "alt": "Alt_L", "meta": "Super_L",
             "super": "Super_L", "win": "Super_L", "cmd": "Super_L", "altgr": "ISO_Level3_Shift"}
BUTTONS = (1, 2, 3, 8, 9)            # left, middle, right, back, forward
WHEEL = {"up": 4, "down": 5, "left": 6, "right": 7}
MOST_TICKS = 60         # as many as the panel's scroll step takes: told as 60, 30 went in (2026-12-24)
TICKS_AT_ONCE, FRAME = 3, 0.017      # of the wheel: Chrome takes the ticks of one frame together and moves a page by its
                                     # window's height at most, however many there were
MOST_TEXT = 20_000
STAGE_WAIT = 3.0                     # how long a card may take to come on the stage
FOCUS_WAIT = 1.0
KEYS_LAND = 0.1                      # an agent's shortcut keeps the keyboard this long: a browser acts on it only then
RECLAIM = 0.15                       # after it, a program that took the keyboard into its own windows gives it back
STILL_WAIT = 0.6                     # a place tied to a still may take this long to show again what the still shows there
SETTLE = 0.1                         # between batches of the wheel tied to a still: what the last one did is drawn by then
AFTER_CALL_OFF = 0.2                 # a drag called off: what it did is drawn by then, and looked at
GESTURES = ("drop", "pan", "draw")   # what a drag tied to stills is: what its release must find (on_still)
PATCH = 28                           # half the side of the square around a place that is compared (card_view.patch)
REACH = 348                          # half the length of the strip a scroller is followed in: a batch moves less than that
MAP_SETTLE = 0.03                    # after characters got a key: programs read the keyboard map again
PER_KEY = 0.002                      # between typed characters: some programs drop what comes faster
LINE = 160                           # as many plain letters go in in one piece
BETWEEN = 0.1                        # before keys lent earlier are lent to other characters
HELD_BUTTON = 45.0                   # a button stays down this long after the last word of whoever pressed it
HELD_KEY = 3.0                       # a key stays down this long unless it is pressed again (a terminal that lost the
                                     # keyboard never says that a key came up; its repeats say that it has not)
MARGIN = 40                          # a point this close to the visible edge of a window larger than the stage moves it
OFF = 12                             # a thing is taken up once it was pulled this far (a click is not one)
TAKEN_UP = 0.35                      # ... and by then: a page says so to the X server (XdndSelection); one that moves it itself never does
CARRY = 0.06                         # between two moves over the place where it is let go
SHIELD = b"opencode-shield"
MEDIA_KEYS = 147                     # from this key code on there are only a multimedia keyboard's keys and F13 to F24
HOLES = {149, 154, 168, 178, 183, 184, 189, 197, 202, 217, 219, 222, 230, 248}     # no key at all: xdotool and x11vnc
                                     # borrow these
PLACES = {148, 150, 163, 164, 166, 167, 171, 172, 173, 174, 179, 180, 181, 191, 192, 193, 194, 195, 196, 208, 212, 215, 218,
          223, 225, 232, 233, 237, 238, 246}     # Chrome, and what is built on it, goes by the place of these, whatever
                                     # character is on them: Back, Reload (a form that was filled in is empty again), Home,
                                     # Search, Sleep, Print, play and pause, F13 to F18
HAND = 2.0                           # the shield stays aside this long at most for one act of an agent's
TELL = 1.0                           # an agent's act that goes on is told again this often (activity.json)
ASIDE = 1.5                          # whoever changes who holds a window waits this long for the hands at most
UNUSED = 10.0                        # a nested screen's connection that nobody used for this long is closed: it would be
                                     # told of every change of that screen's keyboard map
SILENCE = 2.0                        # a nested screen that did not answer is not waited for again for this long
CLICKS = 0.02                        # between the clicks of a double click
TAP = 0.1                            # a key or a button of one tap is down this long, as a person's: a program that looks at them once
                                     # a frame (a game) saw none of 20 keys that came up at once, and a key that the person held for two
                                     # seconds in 3 of 120 frames (2026-12-24)
PASSING = 1.0                        # the window manager has passed a click on by then, at the latest
MOST_DEEDS = 60                      # what is remembered of what the user did in a card
CLICKED_INTO = 30.0                  # what is typed this soon after a click into a field went into it
RUN = {"scroll": 2.0, "typed": 5.0, "key": 2.0, "shortcut": 2.0}      # this close together it is one deed
KEYS = {"esc": "Escape", "enter": "Return", "backspace": "BackSpace", "pageup": "Prior", "pagedown": "Next", "del": "Delete",
        "ins": "Insert", "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End",
        "tab": "Tab", "space": "space", "plus": "plus", "minus": "minus", "delete": "Delete", "insert": "Insert",
        "return": "Return", "escape": "Escape"}


def keysym(name):
    """The X key symbol of a name ("Return", "ctrl"'s key, "F5") or of one character; None when there is none."""
    from Xlib import XK
    name = KEYS.get(name.lower(), name) if len(name) > 1 else name
    if len(name) == 1:
        return char_keysym(name)
    if not getattr(keysym, "loaded", False):
        for group in ("xkb", "xf86"):
            try:
                XK.load_keysym_group(group)
            except ImportError:
                pass
        keysym.loaded = True
    return XK.string_to_keysym(name) or (XK.string_to_keysym(name[0].upper() + name[1:]) if name else 0) or None


def char_keysym(char):
    code = ord(char)
    if char in "\n\r":
        return 0xFF0D
    if char == "\t":
        return 0xFF09
    if code == 0x1B:
        return 0xFF1B
    if code in (0x08, 0x7F):
        return 0xFF08
    if code < 0x20:
        return None
    return code if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF else 0x01000000 + code


def lendable(row):
    """Whether a key code may be lent: a key that has nothing on it, or only what no character needs: a media key, F13 and
    up, or a character that was lent to it before (by a feed that is gone)."""
    return all(symbol >= 0x01000100 or 0xFFCA <= symbol <= 0xFFE0 for symbol in row if symbol)


def key_of(name):
    """(the modifiers, the key symbol) of "ctrl+shift+Left", "a", "+", "ctrl++"."""
    parts = [name] if name == "+" else name.replace("++", "+plus").split("+")
    last = parts[-1]
    return parts[:-1], keysym(MODIFIERS[last.lower()] if last.lower() in MODIFIERS and len(last) > 1 else last) if last else None


def is_modifier(symbol):
    """As Xlib has it (IsModifierKey): Shift, Control, Alt, Super and the like."""
    return 0xFFE1 <= symbol <= 0xFFEE or 0xFE01 <= symbol <= 0xFE13 or symbol in (0xFF7E, 0xFF7F)


def writes(symbol):
    """Whether a key symbol is a character (also of the number pad, and one that only becomes part of one: a dead key)."""
    return symbol is not None and (0x20 <= symbol < 0xFE00 or 0x01000000 <= symbol < 0x02000000 or
                                   0xFE50 <= symbol <= 0xFE93 or symbol == 0xFF80 or 0xFFAA <= symbol <= 0xFFBD)


def puts_in(request):
    """Whether a request may put something into a field: text, a character, a shortcut (one of them pastes)."""
    return request["op"] == "text" or request.get("action") != "release" and writes(key_of(str(request.get("key") or " "))[1])


def listed(names):
    """The modifiers of a request."""
    if names is not None and not (isinstance(names, (list, tuple)) and all(isinstance(name, str) for name in names)):
        raise Refused("BAD_REQUEST", "修饰键要写成一个列表")
    return list(names or ())


def whole(value, name):
    """A whole number of a request."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise Refused("BAD_REQUEST", f"这个数不对：{name}") from None


class Away(Exception):
    """What an act needs is not there (yet): another window on top, the keyboard elsewhere, another hand holding a button
    down. Nothing was sent; it is tried again until its time is up, then `refusal` is the answer."""

    def __init__(self, refusal):
        super().__init__(refusal.code)
        self.refusal = refusal


class Missed(Exception):
    """A place no longer shows what a step there is aimed at (Sight): nothing of the step was sent. `again`: it may show it
    again in a moment (a window coming on the stage); not so a scroller that something else took the place of."""

    def __init__(self, again=True):
        super().__init__("missed")
        self.again = again


class Resized(Exception):
    """The window got another size since the place in it was looked up: nothing was sent (Inputs.act looks it up again, or says so)."""


class CalledOff(Exception):
    """A drag was called off (Inputs.call_off): `how`."""

    def __init__(self, how):
        super().__init__(how)
        self.how = how


class Sight:
    """What a place of a card (x, y: its own pixels) must show right before a step there commits: a press, a batch of the
    wheel, a drag's release. `about(left)`: what its elements say, within `left` seconds (True, False, or None when they
    cannot tell), asked before the X server is held (the program answers it); then, where they did not say True,
    `judge(picture, top left)` on the pixels the screen shows around the place (`half`: half the width and height read),
    read with the X server held in the very stream the step goes in: nothing is drawn between the look and the step."""

    def __init__(self, x, y, judge, about=None, half=(PATCH, PATCH), again=True):
        self.x, self.y, self.judge, self.about, self.half, self.again = x, y, judge, about, half, again


class Aim:
    """What the steps of one act tied to stills must find (Inputs.on_still): `press` right before its button goes down or
    its wheel turns, `release` right before a drag lets go (called off after STILL_WAIT), `back` where it was pressed,
    `calls_off`: the window is told to forget the gesture (a device's), `places` (still, square, x, y) of both ends, looked
    at once a drag was called off."""

    def __init__(self, press=(), release=(), back=None, calls_off=False, places=(), batch=False):
        self.press, self.release, self.back = list(press), list(release), back
        self.calls_off, self.places, self.batch = calls_off, list(places), batch
        self.drawing = False


class Trail:
    """A scroller followed from batch to batch of the wheel: before each batch, what is around the place must be what was
    there before the last one, moved along the way that one scrolled (moved_along), not something that came in its place
    (a list that closed, a pane that moved over: Codex review screens2, 7)."""

    def __init__(self, x, y):
        self.x, self.y, self.last = x, y, None

    def sight(self, axis):
        def judge(there, at):
            if self.last is not None and not moved_along(self.last, there, at, self.x, self.y):
                return False
            self.last = (there, at, axis)
            return True
        return Sight(self.x, self.y, judge, half=(PATCH, REACH) if axis == "y" else (REACH, PATCH), again=False)


def nonblank_strip(strip):
    """A strip with real edges or texture: uniform blank strips cannot witness scroll movement (#5)."""
    from PIL import ImageStat
    if strip is None or strip.width < 3 or strip.height < 3:
        return False
    if card_view.edges(strip).histogram()[255] >= 16:
        return True
    return max(ImageStat.Stat(strip).stddev) >= 6.0


def moved_along(last, there, at, x, y):
    """Whether what the strip `there` (its top left `at`, in the card's own pixels) shows around (x, y) is what `last`'s
    strip (picture, top left, axis) showed, moved only along its axis: the same rows (or columns) somewhere else, in the
    part both strips have. The rows are matched by their brightness first, the best few then as card_view.differs tells
    squares apart."""
    from PIL import Image
    image, origin, axis = last
    if axis == "x":
        image, there = image.transpose(Image.TRANSPOSE), there.transpose(Image.TRANSPOSE)
        origin, at, x, y = origin[::-1], at[::-1], y, x
    x0 = max(int(x) - PATCH, at[0], origin[0])
    x1 = min(int(x) + PATCH, at[0] + there.width, origin[0] + image.width)
    if x1 - x0 < 8:
        return False
    was = image.crop((x0 - origin[0], 0, x1 - origin[0], image.height))
    now = there.crop((x0 - at[0], 0, x1 - at[0], there.height))
    if not nonblank_strip(was) or not nonblank_strip(now):
        return False

    def rows(picture):
        return list(picture.convert("L").resize((1, picture.height), Image.BOX).getdata())
    old, new, h = rows(was), rows(now), 2 * PATCH
    costs = []
    for d in range(-REACH, REACH + 1):              # what is at row r now was at row r + d
        low, high = max(at[1], origin[1] - d), min(at[1] + now.height, origin[1] + was.height - d)
        if high - low < h:
            continue
        top = min(max(int(y) - PATCH, low), high - h)      # the rows both have nearest to the place
        a, b = top - at[1], top + d - origin[1]
        costs.append((sum(abs(new[a + i] - old[b + i]) for i in range(h)), d, a, b))
    costs.sort()
    return any(not card_view.differs(was.crop((0, b, was.width, b + h)), now.crop((0, a, now.width, a + h)))
               for _, _, a, b in costs[:3])


class Held:
    """What one client holds down, to be let go when it goes away."""

    def __init__(self):
        self.buttons, self.keys = {}, {}             # hands -> set of buttons; hands -> {keysym: (keycode, since)}
        self.whose = {}                              # (hands, "button" or "key", which) -> (card id, "user" or "agent")
        self.taps = set()                            # (hands, keysym) of the keys that are down for a tap only: they come up by themselves (up_after)
        self.proxies = {}                            # (hands, button) -> private held gesture
        self.cards = {}                              # hands -> last card with an active press
        self.heard = time.monotonic()                # when this client last asked for anything

    def holds(self, hands):
        """Whether it has that pointer or keyboard in hand, so that nobody else may use it: not for the moment of a tap."""
        return bool(self.buttons.get(hands)) or any((hands, symbol) not in self.taps for symbol in list(self.keys.get(hands, ())))

    def _device_cancel(self, hands, buttons):
        card = self.cards.get(hands)
        if 1 in buttons and card is not None and device_card.hosted(card):
            try:
                device_call_off(hands, card)
            except Exception:  # noqa: BLE001
                pass

    def press(self, hands, card, by, button):
        self.heard = time.monotonic()
        with hands.lock:
            self.buttons.setdefault(hands, set()).add(button)
            self.cards[hands] = card
            self.whose[(hands, "button", button)] = (card.id, by)
            hands.holder = self

    def release(self):
        for hands in set(self.buttons) | set(self.keys):
            with hands.lock:
                buttons, codes = self.buttons.pop(hands, set()), self.ours(hands, self.keys.pop(hands, {}))
                try:
                    for number in list(buttons):
                        channel = self.proxies.pop((hands, number), None)
                        if channel:
                            channel.close()
                            buttons.remove(number)
                    self._device_cancel(hands, buttons)
                    for button in buttons:
                        hands.button(button, False)
                    for code in codes:
                        hands.key(code, False)
                    hands.d.sync()
                except Exception:  # noqa: BLE001 - that screen is gone, or stands still
                    hands.owe(buttons, codes)
                if hands.holder is self:
                    hands.holder = None
                self.cards.pop(hands, None)
        self.whose.clear()
        self.taps.clear()

    def let_go(self, button=None, symbol=None, only=None):
        """A button, or a key, comes up wherever it is down (`only`: there)."""
        for hands in set(self.buttons) | set(self.keys):
            if only is not None and hands is not only:
                continue
            with hands.lock:
                buttons, codes = [], []
                if button in self.buttons.get(hands, ()):
                    self.buttons[hands].discard(button)
                    buttons.append(button)
                if symbol in self.keys.get(hands, {}):
                    codes = self.ours(hands, {symbol: self.keys[hands].pop(symbol)})
                try:
                    for number in list(buttons):
                        channel = self.proxies.pop((hands, number), None)
                        if channel:
                            channel.close()
                            buttons.remove(number)
                    self._device_cancel(hands, buttons)
                    for number in buttons:
                        hands.button(number, False)
                    for code in codes:
                        hands.key(code, False)
                    if hands.holder is self and not self.holds(hands):
                        hands.holder = None
                        self.cards.pop(hands, None)
                    if buttons or codes:
                        hands.d.sync()
                except Exception:  # noqa: BLE001 - that screen is gone, or stands still
                    hands.owe(buttons, codes)

    def down(self, hands, card, by, symbol, code, tap=False):
        """A key goes down, and is this client's to let go of. `tap`: it comes up a moment later (up_after). One that is still down from the tap before
        is let go of first (Hands.key): so a key that is held repeats itself, and a terminal says of it only that."""
        hands.key(code, True)
        hands.presser[code] = (self, symbol)
        self.keys.setdefault(hands, {})[symbol], self.whose[(hands, "key", symbol)] = (code, time.monotonic()), (card.id, by)
        (self.taps.add if tap else self.taps.discard)((hands, symbol))

    def ours(self, hands, keys):
        """The codes of these keys, without one that was pressed since by another client or under another name: X knows one state of a key, and it is
        theirs (the end of one client's tap let go of what another held)."""
        return [code for symbol, (code, _) in keys.items() if hands.presser.get(code, (self, symbol)) == (self, symbol)]

    def up_after(self, hands, symbol, wait):
        """The key of a tap comes up when it was down for as long as a person's, unless it was pressed again by then. `wait`: before this returns."""
        with hands.lock:
            since = self.keys.get(hands, {}).get(symbol, (None, None))[1]
        if since is None:                            # (a chord, and an agent's key in a page: up again at once)
            return

        def up():
            with hands.lock:
                if self.keys.get(hands, {}).get(symbol, (None, None))[1] == since:
                    self.let_go(symbol=symbol, only=hands)
        if wait:
            time.sleep(TAP)
            return up()
        later = threading.Timer(TAP, up)
        later.daemon = True
        later.start()

    def let_go_of(self, card, who=None):
        """What was pressed in a card (by the user, by an agent, by anybody) comes up."""
        for (hands, kind, which), (ident, by) in list(self.whose.items()):
            if ident == card.id and who in (None, by):
                self.whose.pop((hands, kind, which), None)
                self.let_go(**({"button": which} if kind == "button" else {"symbol": which}), only=hands)

    def tire(self):
        """Keys that have been down for too long come up, and buttons whose owner fell silent."""
        if any(self.buttons.values()) and time.monotonic() - self.heard > HELD_BUTTON:
            for button in {b for buttons in list(self.buttons.values()) for b in list(buttons)}:
                self.let_go(button)
        for hands, keys in list(self.keys.items()):
            if any(time.monotonic() - since > HELD_KEY for _, since in list(keys.values())):
                with hands.lock:
                    codes = self.ours(hands, {symbol: keys.pop(symbol) for symbol, (_, since) in list(keys.items()) if time.monotonic() - since > HELD_KEY})
                    try:
                        for code in codes:
                            hands.key(code, False)
                        hands.d.sync()
                    except Exception:  # noqa: BLE001 - that screen is gone, or stands still
                        hands.owe((), codes)


def device_call_off(hands, card):
    """Tell `device_host` directly via ClientMessage that a drag is called off before releasing."""
    from Xlib import X, protocol
    atom = hands.d.intern_atom("_OPENCODE_GESTURE")
    call_off_atom = hands.d.intern_atom("_OPENCODE_CALL_OFF")
    w = hands.d.create_resource_object("window", card.wid)
    w.send_event(protocol.event.ClientMessage(window=w, client_type=atom, data=(32, [call_off_atom, 0, 0, 0, 0])),
                 event_mask=X.NoEventMask)
    hands.d.sync()


class Hands:
    """The pointer and keyboard of one X server, shared by every client (they are one pointer and one keyboard). `nested`: of
    a screen in a window, whose server may stand still. `own`: nobody else's hand reaches it, so what is down when it is
    first connected was left down by a feed that is gone. Shared servers track feed-owned inputs via `ledger_path` (#10)."""

    def __init__(self, display_name, auth, nested=False, own=True, ledger_path=None):
        self.display_name, self.auth, self.nested, self.own = display_name, auth, nested, own
        self.ledger_path = ledger_path
        self.feed_down = set()
        self.presser = {}                            # keycode -> (the client that pressed it last, by which key symbol)
        self.lock = threading.RLock()
        self.holder = None                           # the client (Held) that holds a button or key down
        self.borrowed_at = -1e9                      # when something was last typed with a lent key
        self.d, self.used, self.silent = None, time.monotonic(), -1e9
        self.owed = set()                            # ("button" or "key", which): comes up as soon as it can be told

    def ready(self):
        """Connected, and its X server answers (with the lock held)."""
        self.used = time.monotonic()
        if self.d is not None:
            try:
                if not (self.nested and nested.flooded(self.d)):
                    self.d.sync()
                    self.settle()
                    return
            except nested.Silent:
                raise self.mute() from None
            except Exception:  # noqa: BLE001 - that X server went away: is there another one?
                pass
            self.drop()
        try:
            self.connect()
        except nested.Silent:
            raise self.mute() from None
        except Exception as error:  # noqa: BLE001
            self.drop()
            raise Refused("NO_SCREEN", "这个窗口的屏幕连不上", reason=f"{type(error).__name__}: {error}"[:120]) from None

    def mute(self):
        """Its X server does not answer: what to say. It is asked anew with the next act, over another connection."""
        self.silent = time.monotonic()
        self.drop()
        return Refused("NOT_RESPONDING", "这个程序没有反应")

    def connect(self):
        if self.nested:
            waits = 0.1 if time.monotonic() - self.silent < SILENCE else nested.ANSWER
            self.d, self.atoms = nested.connect(self.display_name, waits), {}
        else:
            self.d, self.atoms = open_display(self.display_name, self.auth)
        self.d.set_error_handler(lambda *_: None)
        self.root = self.d.screen().root
        self.grabbing = None
        self.symbols, self.lent, self.pool, self.turn = {}, {}, [], 0
        self.stale = True
        if self.own:
            self.own = False                         # from now on what is down is somebody's
            self.owed |= down_now(self.d)
        elif self.ledger_path:
            saved = read_json(self.ledger_path) or {}
            recorded = {("button", int(n)) for n in saved.get("buttons", ())} | \
                       {("key", int(c)) for c in saved.get("keys", ())}
            self.feed_down = recorded & down_now(self.d)
            self.owed |= self.feed_down
        self.settle()

    def _note_ledger(self, kind, which, down):
        if down:
            self.feed_down.add((kind, int(which)))
        else:
            self.feed_down.discard((kind, int(which)))
        if self.ledger_path:
            try:
                stage.write_json(self.ledger_path, {
                    "buttons": sorted(c for k, c in self.feed_down if k == "button"),
                    "keys": sorted(c for k, c in self.feed_down if k == "key"),
                })
            except OSError:
                pass

    def settle(self):
        """What could not be told when it was let go comes up now."""
        for kind, which in list(self.owed):
            self.button(which, False) if kind == "button" else self.key(which, False)
        if self.owed:
            self.d.sync()
            self.owed.clear()

    def owe(self, buttons, codes):
        """These must come up, and it cannot be said now: the connection is another one next time."""
        self.owed |= {("button", number) for number in buttons} | {("key", code) for code in codes}
        self.drop()

    def drop(self):
        d, self.d = self.d, None
        if d is not None:
            nested.close(d)

    def close(self):
        self.drop()

    # ---- raw events ----------------------------------------------------------------------------------------------
    def move(self, x, y):
        from Xlib import X
        from Xlib.ext import xtest
        xtest.fake_input(self.d, X.MotionNotify, x=int(x), y=int(y))

    def button(self, number, down):
        from Xlib import X
        from Xlib.ext import xtest
        if down:
            self.plain()
            self._note_ledger("button", number, True)
        xtest.fake_input(self.d, X.ButtonPress if down else X.ButtonRelease, number)
        if not down:
            self.d.sync()
            self._note_ledger("button", number, False)

    def key(self, code, down):
        from Xlib import X
        from Xlib.ext import xtest
        if down:
            self.plain()
            if ("key", int(code)) in self.feed_down:     # still down, from a tap: X ignores the press of a key that is down, and "[" and "{" are one key
                xtest.fake_input(self.d, X.KeyRelease, code)
            self._note_ledger("key", code, True)
        xtest.fake_input(self.d, X.KeyPress if down else X.KeyRelease, code)
        if not down:
            self.d.sync()
            self._note_ledger("key", code, False)
            self.presser.pop(code, None)

    def plain(self):
        """What is pressed now is no chord with a modifier that was tapped alone a moment before, by whomever: that one comes up first."""
        for held, symbol in list(self.presser.values()):
            if (self, symbol) in held.taps and is_modifier(symbol):
                held.let_go(symbol=symbol, only=self)
                if self.d is None:
                    raise nested.Silent

    @contextlib.contextmanager
    def chord(self, codes):
        """These modifiers down meanwhile. One that is held already stays as it is: let go of and pressed again, Alt opens a window's menu."""
        self.plain()
        if codes:
            held = down_now(self.d)
            codes = [code for code in codes if ("key", code) not in held]
        try:
            for code in codes:
                self.key(code, True)
            yield
            for code in reversed(codes):
                self.key(code, False)
        except Exception:                                # its screen stands still: Ctrl left down would make a shortcut of all that is typed after it
            self.owe((), codes)
            raise

    # ---- the keyboard map ----------------------------------------------------------------------------------------
    def news(self):
        from Xlib import X
        for _ in range(self.d.pending_events()):     # (not while there is more: a program may change its map all the time)
            event = self.d.next_event()
            if event.type == X.MappingNotify:
                self.stale = True
            elif getattr(event, "send_event", False):
                continue
            elif event.type in (X.FocusIn, X.FocusOut):
                if event.mode == X.NotifyNormal:
                    self.grabbing = None
                elif event.type == X.FocusIn and event.mode == X.NotifyGrab and event.detail in (
                        X.NotifyAncestor, X.NotifyInferior, X.NotifyNonlinear):
                    self.grabbing = event.window.id
                elif event.type == X.FocusOut and event.mode in (X.NotifyGrab, X.NotifyUngrab) and (
                        event.detail != X.NotifyPointer and self.grabbing == event.window.id):
                    self.grabbing = None
            elif event.type in (X.UnmapNotify, X.DestroyNotify) and event.window.id == self.grabbing:
                self.grabbing = None

    def watch_menu(self, card):
        from Xlib import X
        for wid in (card.wid, *(e.wid for e in card.extras)):
            self.d.create_resource_object("window", wid).change_attributes(
                event_mask=X.FocusChangeMask | X.StructureNotifyMask)
        self.d.flush()

    def menu_grab(self, card):
        # Under GrabServer, after the failed GrabKeyboard reply. A missing start,
        # a synthetic focus, a sibling card or a different X client proves nothing.
        from Xlib import X
        self.news()
        wid = self.grabbing
        if not wid or not card or wid not in {card.wid, *(e.wid for e in card.extras)}:
            return False
        if (wid ^ card.wid) & ~self.d.display.info.resource_id_mask:
            return False
        try:
            return self.d.create_resource_object("window", wid).get_attributes().map_state == X.IsViewable
        except Exception:
            return False

    def map(self):
        """{key symbol: (key code, needs shift)}, and the codes that characters without a key may borrow."""
        self.news()
        if not self.stale:
            return
        self.stale = False
        low, high = self.d.display.info.min_keycode, self.d.display.info.max_keycode
        rows = self.d.get_keyboard_mapping(low, high - low + 1)
        taken = {code for row in self.d.get_modifier_mapping() for code in row if code}
        self.symbols, pool = {}, []
        for index, row in enumerate(rows):
            code = low + index
            for level, symbol in enumerate(list(row)[:2]):
                if symbol and symbol not in self.symbols and not (code in PLACES and writes(symbol)):
                    self.symbols[symbol] = (code, level == 1)
            if code not in taken and code not in PLACES and lendable(row):
                pool.append(code)
        media = [code for code in pool if code >= MEDIA_KEYS and code not in HOLES]
        self.pool = media if len(media) >= 16 else pool
        self.lent = {symbol: code for symbol, code in self.lent.items()
                     if self.symbols.get(symbol, (None,))[0] == code}

    def lend(self, symbols):
        """Give keys to symbols that have none, going round the codes there are for that: those lent the longest ago are
        taken back first. Codes next to each other are changed in one request: with every one the whole screen (the
        window manager, every program) reads the keyboard anew, and four hundred in a row kept the window manager busy
        for ten seconds."""
        self.map()
        wanted = [symbol for symbol in dict.fromkeys(symbols) if symbol not in self.symbols]
        if not wanted:
            return False
        keep = {self.symbols[symbol][0] for symbol in symbols if symbol in self.symbols}      # also what an earlier feed lent
        codes = []
        for _ in range(len(self.pool)):
            code = self.pool[self.turn % len(self.pool)]
            self.turn += 1
            if code not in keep:
                codes.append(code)
            if len(codes) == len(wanted):
                break
        if len(codes) < len(wanted):
            raise Refused("NO_KEYS", "这个程序的键盘放不下这些字")
        codes.sort()
        self.symbols = {symbol: key for symbol, key in self.symbols.items() if key[0] not in codes}
        self.lent = {symbol: code for symbol, code in self.lent.items() if code not in codes}
        start = 0
        for end in range(1, len(codes) + 1):
            if end == len(codes) or codes[end] != codes[end - 1] + 1:
                self.d.change_keyboard_mapping(codes[start], [[symbol, symbol] for symbol in wanted[start:end]])
                start = end
        for symbol, code in zip(wanted, codes):
            self.lent[symbol], self.symbols[symbol] = code, (code, False)
        self.d.sync()
        time.sleep(MAP_SETTLE)
        self.news()                     # our own changes are known already
        self.stale = False
        return True

    def room(self):
        """How many characters may borrow a key at once: half of the keys there are for that, so that those lent before
        keep theirs while a slow program is still reading what was typed with them."""
        self.map()
        return max(1, len(self.pool) // 2)

    def code(self, symbol):
        self.map()
        if symbol not in self.symbols:
            self.lend([symbol])
        return self.symbols[symbol]

    def locked(self):
        """Caps Lock left on would turn every letter's case."""
        from Xlib import X
        if self.root.query_pointer().mask & X.LockMask:
            code = self.symbols.get(0xFFE5)
            if code:
                self.key(code[0], True)
                self.key(code[0], False)
                self.d.sync()

    def modifiers(self, names):
        codes = []
        for name in listed(names):
            symbol = MODIFIERS.get(str(name).lower())
            if symbol is None:
                raise Refused("BAD_REQUEST", f"不认识的修饰键：{name}")
            codes.append(self.code(keysym(symbol))[0])
        return codes

    # ---- what is where -------------------------------------------------------------------------------------------
    def carries(self):
        """Which window says that something is being dragged out of it (XdndSelection), 0: none does."""
        with self.lock:
            try:
                owner = self.d.get_selection_owner(self.d.intern_atom("XdndSelection")) if self.d is not None else 0
            except Exception:  # noqa: BLE001 - it is not said then
                return 0
            return getattr(owner, "id", owner) or 0

    def top_at(self, x, y):
        """The root frame or its input-only shield at this screen coordinate."""
        from Xlib import error
        child = self.root.translate_coords(self.root, int(x), int(y)).child
        if not child:
            return 0
        try:
            hit = child.translate_coords(self.root, int(x), int(y)).child
            return hit.id if hit and self.is_shield(hit.id) else child.id
        except error.BadWindow:
            return 0

    def origin(self, wid):
        at = self.root.translate_coords(self.d.create_resource_object("window", wid), 0, 0)
        return at.x, at.y

    def focus_top(self):
        """The root's child that has the keyboard, and the window itself."""
        focus = self.d.get_input_focus().focus
        wid = getattr(focus, "id", 0) or 0
        w = focus
        for _ in range(8):
            if wid in (0, 1) or not hasattr(w, "query_tree"):
                return 0, wid
            try:
                parent = w.query_tree().parent
            except Exception:  # noqa: BLE001 - gone
                return 0, wid
            if not parent or parent.id in (0, self.root.id):
                return w.id, wid
            w = parent
        return 0, wid

    def passed_on(self, button, action):
        """Wait until a click is with the program. A window manager looks at every press first (to raise the window and
        give it the keyboard) and then passes it on; until it has, the pointer stands still for everybody: a button that
        was let go of still counts as down. The keyboard does not stand still: what is typed now would overtake the click
        into the field it is meant for."""
        deadline = time.monotonic() + PASSING
        while self.d is not None and action in ("click", "up") and button < 6 and \
                self.root.query_pointer().mask & (0x80 << button) and time.monotonic() < deadline:
            time.sleep(0.002)

    def owned(self, wid, mine):
        """Whether a window is one of `mine`, inside one of them, or a dialog that one of them owns (WM_TRANSIENT_FOR), also
        in the frame the window manager put it in."""
        todo, seen = [wid], set()
        while todo and len(seen) < 32:
            wid = todo.pop()
            if wid in mine:
                return True
            if wid in seen or wid in (0, 1, self.root.id):
                continue
            seen.add(wid)
            w = self.d.create_resource_object("window", wid)
            try:
                parent = w.query_tree().parent
                owner = w.get_wm_transient_for()
            except Exception:  # noqa: BLE001 - gone
                continue
            todo += [one.id for one in (parent, owner) if one]
        return False

    def foreign_keys(self, ours, card=None):
        """Why a key sent now would not reach the window that has the keyboard as the key alone (asked with the X server
        held, before anything is sent): another program holds the keyboard (a menu that is open: the key would be its), or
        a key is down that is not one of `ours` (the person holds Shift in a window of theirs: the agent's key would come as
        Shift and that key). None when nothing is in the way. Holding the keyboard for a moment to find out tells the window
        that has it so twice (FocusOut and FocusIn of a grab), which programs take as nothing."""
        from Xlib import X
        if self.root.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime) != X.GrabSuccess:
            if not self.menu_grab(card):
                return "grabbed"
            return "down" if {code for kind, code in down_now(self.d) if kind == "key"} - set(ours) else None
        self.grabbing = None
        try:
            down = {code for kind, code in down_now(self.d) if kind == "key"}
        finally:
            try:
                self.d.ungrab_keyboard(X.CurrentTime)
                self.d.sync()
            except Exception:  # noqa: BLE001 - ungrab failed: drop connection so server releases grab (#13)
                self.drop()
                raise
        return "down" if down - set(ours) else None

    def grabbed_shortcut(self, codes, code):
        """Whether a passive root key grab intercepts (modifiers + code) before the focused card sees it (#9)."""
        from Xlib import X
        from Xlib.error import BadAccess, CatchError
        mods = 0
        for mod_code in codes:
            sym = self.d.keycode_to_keysym(mod_code, 0)
            if sym in (0xFFE1, 0xFFE2):
                mods |= X.ShiftMask
            elif sym in (0xFFE3, 0xFFE4):
                mods |= X.ControlMask
            elif sym in (0xFFE9, 0xFFEA):
                mods |= X.Mod1Mask
            elif sym in (0xFFEB, 0xFFEC):
                mods |= X.Mod4Mask
        for mask in (mods, mods | X.LockMask, mods | X.Mod2Mask, mods | X.LockMask | X.Mod2Mask):
            catcher = CatchError(BadAccess)
            self.root.grab_key(code, mask, False, X.GrabModeAsync, X.GrabModeAsync, onerror=catcher)
            self.d.sync()
            if catcher.get_error() is not None:
                return True
            self.root.ungrab_key(code, mask)
        self.d.sync()
        return False

    def is_shield(self, wid):
        from Xlib import X
        try:
            win = self.d.create_resource_object("window", wid)
            name = win.get_full_property(self.atoms["_NET_WM_NAME"], X.AnyPropertyType)
            return bool(name) and bytes(name.value) == SHIELD and win.get_attributes().win_class == X.InputOnly
        except Exception:  # noqa: BLE001
            return False


def down_now(d):
    """What is down on a screen: {("button" or "key", which), ...}. A feed that was killed lets go of nothing."""
    mask = d.screen().root.query_pointer().mask
    keys = d.query_keymap()
    return {("button", n) for n in range(1, 6) if mask & (0x80 << n)} | \
        {("key", 8 * byte + bit) for byte, bits in enumerate(keys) for bit in range(8) if bits >> bit & 1}


def give_back(hands, before, revert):
    """The keyboard to where it was before an agent's keys went to a card, with the X server held since: a window, PointerRoot
    or None as it was (Codex review screens2, 3). Nobody can have taken it meanwhile: the server was held."""
    from Xlib import X
    focus = before if before in (X.NONE, X.PointerRoot) else hands.d.create_resource_object("window", before)
    hands.d.set_input_focus(focus, revert, X.CurrentTime)
    hands.d.sync()


class held_server:
    """`with held_server(d):` no other program's request reaches the X server meanwhile: what was just looked at (who
    is on top, who has the keyboard) is still so when the event is sent. Drops the connection on ungrab failure (#13)."""

    def __init__(self, hands_or_d):
        self.hands = hands_or_d if hasattr(hands_or_d, "d") and hasattr(hands_or_d, "drop") else None
        self.d = getattr(hands_or_d, "d", hands_or_d)

    def __enter__(self):
        try:
            self.d.grab_server()
            self.d.sync()
        except Exception:  # noqa: BLE001
            self._drop()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.d.ungrab_server()
            self.d.sync()
        except Exception:  # noqa: BLE001 - ungrab failed: drop connection so server releases grab (#13)
            self._drop()
            if exc[0] is None:
                raise
        return False

    def _drop(self):
        if self.hands is not None:
            self.hands.drop()
        elif self.d is not None:
            nested.close(self.d)


class Inputs:
    """Input into cards: one per feed."""

    def __init__(self, deck, display_name, auth, stills, about=None, ledger_dir=None):
        self.deck, self.display_name, self.auth, self.stills, self.about = deck, display_name, auth, stills, about
        self.ledger_dir = ledger_dir
        self.lock, self.hands = threading.Lock(), {}
        self.told_at_it = (None, False, 0.0)      # what user-hand.json says: (window, a button is down, when)
        self.staged = {}                          # window -> (when it was last asked onto the stage, that request's seq)
        self.deeds = {}                           # card id -> what the user did in it lately, oldest first
        self.parted = {}                          # card id -> its shield, aside for an agent's press that goes on
        self.helds = set()                        # what each client holds down
        self.working = {}                         # card id -> how many acts of agents in it go on
        self.noted = {}                           # card id -> (what its activity.json says, when it was written)
        self.clip_locks = {}                      # screen -> held while this feed changes that screen's clipboard
        self.renewed = None                       # (card, since): whether its picture is one drawn after `since` (screen_feed)

    def begin(self):
        """What the feed before this one left down on the agent screen comes up."""
        try:
            self.hands_of()
        except Refused:                           # no screen yet: nothing is down on it
            pass

    def end(self):
        """What anybody holds down through this feed comes up: the X servers remember it when their clients are gone."""
        for held in list(self.helds):
            held.release()

    def tiring(self):
        """Forever: keys nobody has said anything about for too long come up (Held.tire), so does what could not be let go of while its screen stood
        still (Hands.owe), and connections nobody uses go."""
        while True:
            time.sleep(0.5)
            for held in list(self.helds):
                held.tire()
            for hands in [h for h in list(self.hands.values()) if h.owed]:
                if hands.lock.acquire(blocking=False):
                    try:
                        hands.ready()
                    except Refused:                      # still: the next time round
                        pass
                    finally:
                        hands.lock.release()
            with self.lock:
                unused = [h for h in self.hands.values() if h.nested and h.d is not None and time.monotonic() - h.used > UNUSED]
            for hands in unused:
                if not any(held.holds(hands) for held in list(self.helds)) and hands.lock.acquire(blocking=False):
                    try:
                        if time.monotonic() - hands.used > UNUSED:
                            hands.drop()
                    finally:
                        hands.lock.release()

    def hands_of(self, display_name=None, own=False):
        """The hands on a display, connected. Only who wants these hands waits for them."""
        name = display_name or self.display_name
        with self.lock:
            hands = self.hands.get(name)
            if hands is None:
                outer = name == self.display_name
                ledger_path = None
                if self.ledger_dir is not None:
                    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
                    ledger_path = Path(self.ledger_dir) / f"held-inputs-{safe}.json"
                hands = self.hands[name] = Hands(name, self.auth if outer else "", not outer, (not outer) and own,
                                                 ledger_path=ledger_path)
        with hands.lock:
            hands.ready()
        return hands

    def forget(self, card):
        """A card closed: its own screen, if it had one, is gone with it."""
        self.staged.pop(card.wid, None)
        self.noted.pop(card.id, None)
        with self.lock:
            hands = self.hands.pop(card.display, None) if card.display and card.display != self.display_name else None
        if hands is not None:
            hands.close()

    @contextlib.contextmanager
    def changing(self, card, who):
        """While this lasts nothing is sent into a card; afterwards, when somebody else holds it, what whoever had it (`who`)
        held down there comes up. A hand that cannot be had in time (its screen stands still) is not waited for."""
        taken, deadline = [], time.monotonic() + ASIDE
        with self.lock:
            hands = [h for h in (self.hands.get(self.display_name), self.hands.get(card.display)) if h is not None]
        try:
            for one in dict.fromkeys(hands):
                if one.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    taken.append(one)
            yield
        finally:
            for one in taken:
                one.lock.release()
        self.let_go_of(card, who)

    def let_go_of(self, card, who):
        for held in list(self.helds):
            held.let_go_of(card, who)

    def handed(self, card):
        """A card changed hands (also by the button on its bar, which is another program): what whoever had it held down there
        comes up. Not waited for."""
        if any(ident == card.id for held in list(self.helds) for ident, _ in list(held.whose.values())):
            threading.Thread(target=self.let_go_of, args=(card, {"agent": "user", "human": "agent"}.get(card.mode)),
                             daemon=True).start()

    # ---- who may ---------------------------------------------------------------------------------------------------
    @staticmethod
    def mode(card):
        """Who may act in it, as its control.json says now (the list may be a moment behind)."""
        if not card.dir:
            return "free"
        state = read_json(Path(card.dir) / "control.json")
        return "unknown" if state is None else state.get("mode", "agent") if state else "free"

    def allow(self, card, by, take=False):
        mode = self.mode(card)
        if by == "agent":
            if card.owner != "user":
                raise Refused("NOT_YOURS", "这个窗口有它自己的 Agent 工具", source=card.source)
            if mode != "agent":
                raise Refused("USER_HOLDS" if mode == "human" else "NOT_AGENTS",
                              "用户正在操作这个窗口" if mode == "human" else "这个窗口没有交给 Agent", holder=card.holder)
            return
        if mode in ("human", "free"):
            return
        if mode == "agent" and take and self.take(card):
            return
        self.hint(card)
        if mode == "agent":
            raise Refused("AGENT_HOLDS", "Agent 正在操作这个窗口，先点「我来操作」", holder=card.holder,
                          acting=self.acting(card))
        raise Refused("PAUSED", "这个窗口现在谁也没有在操作，先点「我来操作」", holder=card.holder)

    def acting(self, card):
        """Whether the agent is at work in a card right now (an act of its here, or its step, activity.json)."""
        if self.working.get(card.id):
            return True
        activity = (read_json(Path(card.dir) / "activity.json") if card.dir else None) or {}
        ts = activity.get("ts")
        return bool(activity.get("op")) and activity.get("lasts") is not True and isinstance(ts, (int, float)) and time.time() - ts < ACTING

    def take(self, card):
        """The user clicks into a window the agent holds and is not at work in (the panel asks for this with `take`):
        it is theirs from this click on. While the agent acts, only the button takes it."""
        if not card.dir or self.acting(card):
            return False
        self.taker(card, "click")
        stage.request("look")                     # the tiler takes the shield off at once
        self.deck.fresh(card.id)                  # and the list says whose it is
        return True

    def hint(self, card):
        """The bar of a card the agent holds points at 「我来操作」, as when its shield is clicked."""
        if card.dir:
            try:
                stage.write_json(Path(card.dir) / "hint.json", {"ts": time.time(), "what": "click"})
            except OSError:
                pass

    # ---- the stage -------------------------------------------------------------------------------------------------
    def ask_stage(self, card, by, again=1.0, needed=False, deadline=None):
        """Ask the tiler for the stage, at most once in `again` seconds. `needed`: the user acts in it and it is not
        there; when the last request has been answered and something else went there since, it is asked for at once."""
        now = time.monotonic()
        asked, seq = self.staged.get(card.wid, (-1e9, 0))
        if now - asked < again:
            if not (needed and by == "user" and now - asked > 0.1 and stage.read_state()["handled"] >= seq):
                return
        limits = {"window_frame": card.window_frame} if hasattr(card, "window_frame") else {}
        if by == "agent" and deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            limits["expires"] = time.time() + left
        entry = stage.request("select", wid=card.wid, by=by, **limits, reason="用户在 OpenCode 侧栏里操作它" if by == "user"
                              else "the agent acts in it")
        self.staged[card.wid] = now, entry["seq"]

    def at_it(self, card, down=False):
        """The user acts in a window of their own: an agent's wish waits that long (stage.at_it)."""
        told, now = self.told_at_it, time.time()
        if card.source == "panel" and ((card.wid, down) != told[:2] or now - told[2] > 0.3):
            self.told_at_it = (card.wid, down, now)
            try:
                stage.write_json(stage.user_path(), {"wid": card.wid, "ts": now, "down": down})
            except OSError:
                pass

    @staticmethod
    def staged_now(card):
        """Whether the card is on the stage; without a tiler (no stage was ever written) nothing covers anything."""
        if not stage.state_path().exists():
            return True
        state = stage.read_state()
        return state["selected"] == card.wid and any(
            stage.matches_window(c, card.wid, card.window_frame) for c in state["cards"])

    def when_there(self, hands, held, card, by, act, what, there=None, seconds=STAGE_WAIT, *, expires=None):
        """Do `act` with the hands as soon as what it needs is there: `there(deadline)` waits for it, and while it does
        nobody else's input waits. An act that finds it gone again (Away) is tried again until the time is up. Whose the
        window is is asked each time, with the hands in hand: it may have changed hands meanwhile."""
        deadline = expires if expires is not None else time.monotonic() + seconds
        last = None
        while True:
            if last is not None and time.monotonic() >= deadline:
                raise last
            if there is not None:
                there(deadline)
            with hands.lock:
                try:
                    if hands.d is None:
                        hands.ready()
                    if hands.holder is not None and hands.holder is not held and hands.holder.holds(hands):
                        raise Away(Refused("BUSY", "另一只手正按着鼠标或键盘，什么也没有送进去"))
                    self.allow(self.deck.find(card.id), by)
                    if by == "agent" and there is not None and stage.active_user(time.time()) not in (None, card.wid):
                        raise Away(Refused("NOT_ON_STAGE", "用户正在操作另一个窗口，未发送操作", user=True))
                    if expires is not None and time.monotonic() >= expires:
                        if last is not None:
                            raise last
                        raise Refused("NOT_ON_STAGE", "等待窗口超时，未发送操作，请重新确认画面")
                    if by == 'agent' and not card.display:
                        hands.watch_menu(card)
                    self.note(card, by, what)
                    try:
                        return act()
                    finally:
                        if held.holds(hands):
                            hands.holder = held
                        elif hands.holder is held:
                            hands.holder = None
                except Away as away:
                    last = away.refusal
                    if time.monotonic() >= deadline:
                        raise last from None
                except nested.Silent:
                    raise hands.mute() from None
            time.sleep(0.02)

    def on_stage(self, card, by, reached, deadline, where=None):
        """Put a card on the stage and wait until `reached()` says it is there."""
        while True:
            occupied = by == "agent" and stage.active_user(time.time()) not in (None, card.wid)
            if not occupied and reached():
                return
            if time.monotonic() >= deadline:
                if occupied or not self.staged_now(card):
                    raise Refused("NOT_ON_STAGE", "这个窗口没有换到前面来，什么也没有送进去", **({"user": True} if occupied else {}))
                raise Refused("COVERED", "这个位置上面有另一个窗口，什么也没有送进去", **({"on_top": where()} if where else {}))
            if not occupied and not self.staged_now(card):
                self.ask_stage(card, by, needed=True, deadline=deadline)
            time.sleep(0.02)
            self.allow(self.deck.find(card.id), by)              # closed meanwhile, or somebody else's: said so

    def on_top_there(self, hands, card, by, x, y, deadline, page=False):
        """Wait until the card, or the shield over it, is what lies at a point of it on the screen. `page`: a part of the page was
        named, which lies in the window itself. A list or a menu the page has open is the card's too, and lies over it: it would
        get the press (2026-12-24: a press on a field chose the entry of its open list that lay there, and was told as done). Behind a
        dialog that is to be answered first nothing is pressed at all: a drag beside a page's file dialog was told as done too, what was
        typed next went to the dialog. (A person sees that for themself.)"""
        shut = time.monotonic() + STILL_WAIT                     # one that is just being shut is gone by then

        def top():
            return hands.top_at(*self.reach(hands, card, x, y))

        def ours():
            with hands.lock:                                     # an X connection is one thread's at a time
                wid, now = top(), self.deck.find(card.id)
                if page and wid in {e.wid for e in now.extras}:
                    if time.monotonic() < shut:
                        return False
                    dialog = next((e.title for e in now.extras if e.wid == wid and e.what == "dialog" and e.title), None)
                    raise Refused("COVERED", f"它上面开着「{dialog}」，什么也没有送进去" if dialog else "它上面开着一个列表或菜单，什么也没有送进去",
                                  on_top=self.on_top(hands, wid), **({"dialog": dialog} if dialog else {"menu": True}))
                own = wid in (now.frame, now.wid) or hands.is_shield(wid) and self.staged_now(card)
                front = next((e for e in reversed(now.extras) if e.modal), None) if by == "agent" and own else None
                if front is not None:
                    if time.monotonic() < shut:
                        return False
                    raise Refused("COVERED", f"它前面开着「{front.title or '对话框'}」，要先回答它，什么也没有送进去", dialog=front.title or "")
                return own or wid in self.windows_of(now)

        def where():
            with hands.lock:
                return self.on_top(hands, top())
        self.on_stage(card, by, ours, deadline, where)

    def on_top(self, hands, wid):
        """What lies there instead, for whoever wonders."""
        out = {"xid": wid}
        try:
            w = hands.d.create_resource_object("window", wid)
            g = w.get_geometry()
            out.update(box=[g.x, g.y, g.width, g.height], title=w.get_wm_name(), program=list(w.get_wm_class() or ()))
        except Exception:  # noqa: BLE001 - gone by now
            pass
        popup = self.deck.popups.get(wid)
        if popup is not None:
            out["menu_of"] = popup.owner
        return out

    # ---- places ----------------------------------------------------------------------------------------------------
    def place(self, card, request, size=None):
        """The point of a request in the card's own pixels."""
        width, height = size or card.size
        try:
            x, y = float(request.get("x")), float(request.get("y"))
        except (TypeError, ValueError, OverflowError):
            raise Refused("BAD_REQUEST", "没有说在哪个位置") from None
        if request.get("unit") == "fraction":
            x, y = x * width, y * height
        if not (math.isfinite(x) and math.isfinite(y)):
            raise Refused("BAD_REQUEST", "没有说在哪个位置")
        return x, y

    def clamp(self, card, x, y, size=None):
        width, height = size or card.size
        return min(max(0, int(x)), width - 1), min(max(0, int(y)), height - 1)

    def inside(self, card, x, y, size=None):
        width, height = size or card.size
        if not (0 <= x < width and 0 <= y < height):
            raise Refused("OUTSIDE", "这个位置不在窗口里", size=[width, height])

    def windows_of(self, card):
        return {card.frame, card.wid, *(e.wid for e in card.extras)}

    # ---- the pointer -------------------------------------------------------------------------------------------------
    def pointer(self, request, held, aim=None):
        """`aim` (on_still): what the places of the act must show at the last moment before each step that commits (Aim)."""
        action = request.get("action", "move")
        if action not in ("move", "down", "up", "click", "scroll", "drag"):
            raise Refused("BAD_REQUEST", f"不认识的动作：{action}")
        button = whole(request.get("button", 1) or 1, "button")
        if button not in BUTTONS:
            raise Refused("BAD_REQUEST", f"不认识的按键：{button}")
        down = any(button in buttons for buttons in list(held.buttons.values()))
        by = "agent" if request.get("by") == "agent" else "user"
        try:
            with self.at_work(request.get("card"), by):
                return self.act(request, held, by, action, button, aim)
        except Exception:
            # Whatever became of the window, the button comes up; one that went down for what failed does not stay down
            if action == "up" or action in ("down", "click", "drag") and not down:
                held.let_go(button)
            raise

    @contextlib.contextmanager
    def at_work(self, ident, by):
        """While an agent's act in a card lasts, it acts there."""
        if by != "agent" or not isinstance(ident, str):
            yield
            return
        with self.lock:
            self.working[ident] = self.working.get(ident, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                self.working[ident] -= 1
                if not self.working[ident]:
                    del self.working[ident]

    def act(self, request, held, by, action, button, aim=None):
        """What is named (a selector, a path) is found again at the press itself, and so where it is then: a page's window grows to the
        size of its panel in its first second, and what was pressed where it had been before that hit the blank below it and was told as
        done, three times of three (2026-12-24)."""
        for again in (True, True, False):
            try:
                return self.act_once(request, held, by, action, button, aim)
            except Resized:
                card, name = self.deck.find(request.get("card")), self.named(request)
                if not again or name is None:
                    raise Refused("RESIZED", "窗口刚变了大小，里面的位置都变了，什么也没有送进去，请重新看一眼", size=list(card.size)) from None
                was, until = None, time.monotonic() + RECLAIM * 4           # (what is in it follows a moment later)
                while time.monotonic() < until and was != (was := self.about.spot(card, name)):
                    time.sleep(0.08)

    def named(self, request):
        """What an act is aimed at by its name instead of a place."""
        name = request.get("selector") or request.get("path")
        return name if isinstance(name, str) and request.get("x") is None and self.about is not None else None

    def act_once(self, request, held, by, action, button, aim=None):
        # Finding a selector can itself wait for the front window. It spends the
        # same budget as staging. A release or a held gesture must still finish.
        expires = time.monotonic() + STAGE_WAIT if by == "agent" else None
        card = self.deck.find(request.get("card"))
        info = card.info or {}
        proxy = info.get("kind") == "device" or bool(info.get("mirror"))
        if proxy and (request.get("still") or request.get("to_still") or aim is not None):
            if (action == "drag" and info.get("kind") == "device" and device_card.hosted(card)
                    and not device_card.calls_off(card)):
                raise Refused("CANNOT_CALL_OFF", "设备窗口不支持取消拖动")
            if not proxy_pointer.advertised(card):
                raise Refused("PROXY_VERIFICATION_UNAVAILABLE", "这个窗口的旧版输入服务无法核对画面，请重新打开窗口")
            if request.get("modifiers"):
                raise Refused("PROXY_MODIFIERS_UNAVAILABLE", "定格画面的操作暂不支持组合键")
        self.allow(card, by, take=request.get("take") is True and action in ("down", "click", "drag"))
        if action in ("down", "click", "drag", "scroll"):
            self.mirror_shown(card, by)
        still_id = request.get("still")
        to_still_id = request.get("to_still") if action == "drag" else None
        if still_id or to_still_id:
            still = self.stills.find(still_id, card.id) if still_id else None
            end_still = self.stills.find(to_still_id, card.id) if to_still_id else still
            if (still_id and still is None) or (to_still_id and end_still is None):
                raise Refused("NO_STILL", "这张定格的画面已经不在了，请重新定格", card=card.id, still=still_id or to_still_id)
            return self.on_still(card, still, end_still, request, held, by, action, button)
        hands, nested_screen = self.way(card, by)
        geometry = hands.root.get_geometry() if nested_screen else None
        size = (geometry.width, geometry.height) if geometry else card.size
        page = request.get("page") is True and by == "agent"        # words of the page, named: they have a place and no selector
        if self.named(request) is not None:
            (x, y), page = self.about.spot(card, self.named(request))
        else:
            of = request.get("of")
            if isinstance(of, (list, tuple)) and len(of) == 2 and tuple(of) != tuple(size):             # a place of a look at another size
                raise Resized()
            x, y = self.place(card, request, size)
        pressed = held.buttons.setdefault(hands, set())
        if action == "drag":
            return self.drag(card, request, held, by, x, y, button, aim, size, page)
        if action == "scroll" and not (aim is not None and aim.batch) and \
                (aim is not None or max(abs(self.ticks(request.get(way, 0))) for way in ("amount", "dx")) > TICKS_AT_ONCE):
            return self.scroll(card, request, held, by, x, y, aim, page)
        if pressed or action == "up":
            x, y = self.clamp(card, x, y, size)
        else:
            self.inside(card, x, y, size)
        moved = action == "scroll" or action == "move" and not pressed          # nothing opens because of that
        if by == "user":
            self.did(card, action, x, y, button, request, size)
        if action != "move":
            self.goes_on(card)
        guarded = not pressed and action != "up"
        sights = aim.press if aim is not None and action in ("down", "click", "scroll") else \
            aim.release if aim is not None and action == "up" else ()
        ending = aim is not None and action == "up" and bool(sights)
        channel = held.proxies.get((hands, button))
        if channel and (channel.directory != Path(card.dir or ".") or channel.wid != card.wid or channel.by != by or
                        action not in ("move", "up")):
            raise Refused("BUSY", "请先在原窗口结束当前手势")
        bound = channel is not None or (proxy and aim is not None and action in ("down", "click", "scroll"))
        control = proxy_pointer.stamp(Path(card.dir)) if bound else None
        if bound and nested_screen:
            raise Refused("PROXY_VERIFICATION_UNAVAILABLE", "不能在嵌套窗口中转发这次操作")

        def strike():
            modifiers = hands.modifiers(request.get("modifiers"))
            tap = nested_screen and action == "click" and not modifiers and whole(request.get("clicks", 1) or 1, "clicks") <= 1

            def run():
                self.strike(hands, card, "down" if tap else action, button, request, modifiers, pressed)
                if action == "down" or tap:
                    held.whose[(hands, "button", button)] = (card.id, by)
            # What it is aimed at is looked at once the window is where it will be (moved onto the screen, the shield
            # aside) and the pointer is about to go there, the pixels with the X server held up to the step (Codex review
            # screens2, 6). A press that finds it gone sends nothing (tried again while there is time); a drag's release
            # waits STILL_WAIT for its end, all checks included (12), and is called off after that.
            until = time.monotonic() + STILL_WAIT
            while True:
                try:
                    if nested_screen:
                        try:
                            self.in_nested(hands, x, y, run, sights, until, size)
                            if tap:
                                time.sleep(TAP)
                        finally:
                            if tap:
                                held.let_go(button, only=hands)
                        hands.passed_on(button, action)
                    else:
                        self.on_screen(hands, card, by, x, y, run, guarded, lambda: bool(pressed),
                                       lambda: hands.passed_on(button, action), moved, action in ("down", "click"),
                                       sights, until, proxy=(held, action, button, request, channel, control, bool(aim and aim.drawing)) if bound else None,
                                       size=card.size if guarded else None)
                    return
                except Missed as missed:
                    if not ending:
                        refusal = Refused("CHANGED", "窗口里这个位置已经和定格的画面不一样了，什么也没有送进去")
                        raise (Away(refusal) if missed.again else refusal) from None
                    if time.monotonic() > until:
                        if channel:
                            held.let_go(button, only=hands)
                            raise CalledOff("device" if aim.calls_off else "back") from None
                        raise CalledOff(self.call_off(hands, card, nested_screen, button, pressed, aim)) from None
                    time.sleep(0.05)
        try:
            if nested_screen or not guarded:
                self.when_there(hands, held, card, by, strike, action, None)
            else:
                self.when_there(hands, held, card, by, strike, action,
                                lambda deadline: self.on_top_there(hands, card, by, x, y, deadline, page), expires=expires)
        except CalledOff as off:
            raise self.called_off(card, aim, off.how) from None
        if nested_screen and action in ("down", "click", "scroll", "drag"):
            self.ask_stage(card, by, again=5.0)
        elif not nested_screen and by == "user":
            self.at_it(card, held.holds(hands))
        # Deck records a fraction of the outer card; translate a nested-screen point to the same fraction.
        self.deck.acted(card, by, (x * card.box[2] / max(1, size[0]), y * card.box[3] / max(1, size[1])), moved,
                        done="pressed" if action in ("down", "click", "drag") else None)
        self.note(card, by, action, again=0.0)
        return {"ok": True, "at": [round(x, 1), round(y, 1)], "size": list(size)}

    def part(self, request):
        """What a page does itself with a part of it, where a hand would first have to find it: scrolled into view ("bring"), chosen
        from what a field offers ("choose"). `path`: which part, as card_about tells it. And left as with a click beside it ("leave")."""
        by, op = "agent" if request.get("by") == "agent" else "user", request["op"]
        card = self.deck.find(request.get("card"))
        with self.at_work(card.id, by):
            self.allow(card, by)
            if card.kind != "web" and op != "choose":           # (the sliders of a program are put to a number all the same)
                raise Refused("NOT_A_PAGE", "这个窗口不是网页", card=card.id)
            box, told = getattr(self.about, op)(card, request)
        point = (box[0] + box[2] / 2, box[1] + box[3] / 2) if box else None
        self.deck.acted(card, by, point, op == "bring", done="pressed" if op == "choose" else None)
        self.note(card, by, op, again=0.0)
        return {"ok": True, **told}

    def bar(self, card, what):
        """An agent's step that the browser's own bar is for ("back", "forward", "reload", "address"): whether the browser did it by itself."""
        with self.at_work(card.id, "agent"):
            self.allow(card, "agent")
            done = self.about is not None and self.about.bar(card, what)
        if done:
            self.deck.acted(card, "agent")
            self.note(card, "agent", what, again=0.0)
        return done

    def goes_on(self, card):
        """Somebody goes on working in a program whose closing was asked for (it asked back, and they said no): a window that
        it puts away later is no closed program any more (card_host.py)."""
        if card.kind == "app" and card.dir:
            try:
                os.unlink(Path(card.dir) / "closing")
            except OSError:
                pass

    def drag(self, card, request, held, by, x, y, button, aim=None, size=None, page=False):
        """A whole drag in one request: pressed at the place, moved through `to` (points like x and y), let go. `aim`: what
        is asked right before the press and right before letting go (pointer). As a hand does it: off its place a little, and once the
        program has taken it up in small moves to where it goes, and there it rests. Let go 40 ms after the press, a page had only just begun to
        carry the thing and dropped it nowhere, four times of four, and that was told as done (2026-12-24)."""
        points = self.way_points(card, request, size)
        common = {"op": "pointer", "card": card.id, "by": by, "button": button, "modifiers": request.get("modifiers")}
        hands, taken, last = self.way(card, by)[0], False, (x, y)
        device = (card.info or {}).get("kind") == "device"          # (a finger: its own way, and nothing carried says so there)

        def go(px, py, rest=0.01):
            nonlocal last
            time.sleep(rest)
            self.pointer({**common, "action": "move", "x": px, "y": py}, held)
            last = px, py
        before = hands.carries()
        self.pointer({**common, "action": "down", "x": x, "y": y, "page": page}, held, aim)
        try:
            for n, (px, py) in enumerate(points):
                (fx, fy), far = last, math.dist(last, (px, py))
                steps = 1 if device else max(1, min(12, round(far / 24)))
                for step in range(1, steps + 1):
                    go(fx + (px - fx) * step / steps, fy + (py - fy) * step / steps)
                    if n == 0 and step == 1 and far > OFF and not device:
                        until = time.monotonic() + TAKEN_UP
                        while not taken and time.monotonic() < until:
                            time.sleep(0.01)
                            taken = hands.carries() != before
            if taken:                       # what is carried is told where it is with every move, and says each time whether it may stay there
                for off in (1, 0):
                    go(last[0] + (off or -1), last[1], CARRY)
        finally:
            time.sleep(CARRY if taken else 0.02)
            px, py = last
            answer = self.pointer({**common, "action": "up", "x": px, "y": py}, held, aim)
        return answer

    def call_off(self, hands, card, nested_screen, button, pressed, aim):
        """A drag that must not end where it was going (with the hands held). A device's window (device_host.py) is told to
        forget the gesture before the button comes up, in the same stream: the X server hands it over first, and nothing
        goes to the device (Codex review screens2, 5). Anywhere else the pointer goes back to where it was pressed and the
        button comes up there, with nothing else sent (an Escape could close a dialog instead: 9); what that did is
        looked at afterwards (called_off). Returns how it was called off."""
        from Xlib import X, protocol
        how = "device" if aim.calls_off else "back"
        try:
            if how == "device":
                with held_server(hands.d):
                    told = protocol.event.ClientMessage(window=card.wid, client_type=hands.d.intern_atom(device_card.GESTURE),
                                                        data=(32, [hands.d.intern_atom(device_card.CALL_OFF), 0, 0, 0, 0]))
                    hands.d.send_event(card.wid, told, event_mask=0)
                    if button in pressed:
                        hands.button(button, False)
                        pressed.discard(button)
                    hands.d.sync()
            elif nested_screen:
                hands.move(*aim.back)
                hands.d.sync()
            else:
                sx, sy = self.reach(hands, self.deck.find(card.id), *aim.back)
                hands.move(sx, sy)
                hands.d.sync()
        finally:                                # whatever became of the window, the button comes up (the pointer did not go on)
            if button in pressed:
                hands.button(button, False)
                pressed.discard(button)
            hands.d.sync()
        return how

    def called_off(self, card, aim, how):
        """What a drag that was called off is answered: whether nothing was dropped is said only when acknowledged by the
        host adapter (device CALL_OFF or verified expect abort); pictures alone never establish dropped=False (#6)."""
        if how == "device":
            return Refused("CHANGED", "拖动的终点已经和定格的画面不一样了：拖动已取消，什么也没有送到设备上", dropped=False)
        return Refused("CHANGED", "拖动的终点已经和定格的画面不一样了：已经在起点松开，但画面或控制无法保证未放下，请重新定格确认",
                       dropped=None)

    def way_points(self, card, request, size=None):
        """Where a drag goes, in the card's own pixels."""
        path = request.get("to")
        if not isinstance(path, list) or not 1 <= len(path) <= 2000:
            raise Refused("BAD_REQUEST", "拖动要说拖到哪里")
        unit = {"unit": "fraction"} if request.get("unit") == "fraction" else {}
        return [self.place(card, {"x": p[0], "y": p[1], **unit}, size) for p in path if isinstance(p, list) and len(p) == 2]

    def scroll(self, card, request, held, by, x, y, aim=None, page=False):
        """A long way with the wheel: a few ticks for every frame the program draws. Tied to a still (`aim`), every batch
        is looked at before it goes: the first against the still, every other against the scroller as it was before the
        last one, moved along the way it scrolls (Trail; Codex review screens2, 7): one batch at a time, down first, then
        to the side, and it stops where what is there is no longer the scroller."""
        left = {way: self.ticks(request.get(way, 0)) for way in ("amount", "dx")}
        common = {"op": "pointer", "card": card.id, "by": by, "action": "scroll", "x": x, "y": y,
                  "modifiers": request.get("modifiers"), "page": page}
        trail = Trail(x, y) if aim is not None else None
        # The leaf at a stationary pointer changes as rows move. Trail compares the moving
        # viewport with the previous batch, including when the leaf has no accessibility ID.
        answer, done = None, 0
        while any(left.values()):
            if trail is None:
                part = {way: max(-TICKS_AT_ONCE, min(TICKS_AT_ONCE, n)) for way, n in left.items()}
            else:
                way = "amount" if left["amount"] else "dx"
                batch = 1 if (card.info or {}).get("mirror") or (card.info or {}).get("kind") == "device" else TICKS_AT_ONCE
                part = {"amount": 0, "dx": 0, way: max(-batch, min(batch, left[way]))}
            left = {way: n - part[way] for way, n in left.items()}
            if answer is not None:
                # A busy Chrome compositor may merge several 17 ms batches into a
                # single viewport-limited scroll. Give it the same settling interval
                # as a guarded scroll. Never replay ticks when movement is unclear.
                time.sleep(SETTLE if trail is None and card.kind == "web" else FRAME)
            step = None
            if trail is not None:
                if answer is not None:
                    time.sleep(SETTLE)          # what the last batch did is drawn by then (a list that closed, a pane that moved)
                step = Aim(press=(aim.press if answer is None else [self.fresh_sight(card)]) +
                           [trail.sight("y" if part["amount"] else "x")], batch=True)
            try:
                answer = self.pointer({**common, **part}, held, step)
            except Refused as refusal:
                if done and refusal.code == "CHANGED":
                    raise Refused("CHANGED", f"滚了 {done} 格后，这个位置已经不是原来那个可以滚动的地方了，剩下的没有滚",
                                  scrolled=done) from None
                raise
            done += abs(part["amount"]) + abs(part["dx"])
        # Let the last batch reach the browser before a following observation.
        # A one-frame wheel movement stays immediate. Never resend input.
        if trail is None and card.kind == "web" and done > TICKS_AT_ONCE:
            time.sleep(SETTLE)
        return answer

    def way(self, card, by):
        """(hands, whether they are a nested screen's). The user's own programs take input on their own screen; an
        agent's window the user was given takes it from the outer screen, where the recorder sees whose it is."""
        if card.display and (card.source == "panel" or by == "agent"):
            return self.hands_of(card.display, own=card.source == "panel"), True
        return self.hands_of(), False
    def strike(self, hands, card, action, button, request, modifiers, pressed):
        clicks = max(1, min(3, whole(request.get("clicks", 1) or 1, "clicks"))) if action == "click" else 0
        with hands.chord(modifiers):
            if action == "down":
                if button not in pressed:
                    hands.button(button, True)
                    pressed.add(button)
            elif action == "up":
                if button in pressed:
                    hands.button(button, False)
                    pressed.discard(button)
            elif action == "click":
                for n in range(clicks):
                    if n:                     # two clicks in the same millisecond are one to Chrome
                        hands.d.sync()
                        time.sleep(CLICKS)
                    hands.button(button, True)
                    hands.button(button, False)
            elif action == "scroll":
                down, right = self.ticks(request.get("amount", 0)), self.ticks(request.get("dx", 0))
                for count, way in ((down, "down" if down > 0 else "up"), (right, "right" if right > 0 else "left")):
                    for _ in range(abs(count)):
                        hands.button(WHEEL[way], True)
                        hands.button(WHEEL[way], False)

    @staticmethod
    def ticks(value):
        try:
            return max(-MOST_TICKS, min(MOST_TICKS, int(value or 0)))
        except (TypeError, ValueError, OverflowError):
            return 0


    def proxy_patches(self, hands, origin, card, sights, x, y):
        """Send the pixels actually checked on the stage, in destination coordinates."""
        specs = []
        for sight in [*sights, Sight(x, y, None)]:
            if sight.judge is not None or sight.about is None:
                point = Sight(sight.x, sight.y, None)
                got = self.screen_part(hands, origin, point)
                if not got:
                    raise Missed(False)
                img, (sx, sy) = got
                box = card_view.clip((sx, sy, img.width, img.height), card.size)
                if not box:
                    raise Missed(False)
                px, py, w, h = box
                if any(old == box for old, *_ in specs):
                    continue
                specs.append((box, img.crop((px-sx, py-sy, px-sx+w, py-sy+h)), "same"))
        patches = card_view.encode_patches(specs)
        if not patches:
            raise Missed(False)
        return patches

    def send_guarded(self, hands, card, by, x, y, proxy, patches):
        held, action, button, request, existing, control, drawing = proxy
        count = max(1, min(3, whole(request.get("clicks", 1) or 1, "clicks"))) if action == "click" else 1
        if action == "scroll":
            dy, dx = self.ticks(request.get("amount")), self.ticks(request.get("dx"))
            if abs(dx) + abs(dy) != 1:
                raise Refused("BAD_REQUEST", "每次只核对一格滚动")
            action, button = "wheel", WHEEL[("down" if dy > 0 else "up") if dy else ("right" if dx > 0 else "left")]
        channel = existing
        # A mirror can commit the entire click sequence under one desktop grab. ADB has no such
        # primitive, so each independently dispatched tap still needs its own live device check.
        batch = count if (card.info or {}).get("mirror") else 1
        for i in range(0, count, batch):
            try:
                if i:
                    time.sleep(CLICKS)
                channel = channel or proxy_pointer.Client(card, by)
                if channel.control != control or control != proxy_pointer.stamp(Path(card.dir)):
                    raise Refused("CHANGED", "操作期间控制权已改变", completed=i)
                channel.submit(action, button, [int(x), int(y)], list(card.size), patches, drawing=drawing and action == "down", clicks=batch)
                reply = channel.result()
                if not reply.get("ok"):
                    code = reply.get("code") or "CHANGED"
                    raise Refused(code, "操作没有得到确认，请重新定格查看", completed=i)
                if action == "down":
                    held.proxies[(hands, button)] = channel
                    held.press(hands, card, by, button)
                elif action == "up":
                    held.let_go(button, only=hands)
                elif action == "move":
                    held.heard = time.monotonic()
            except Refused:
                if existing:
                    held.let_go(button, only=hands)
                raise
            except (OSError, ValueError, KeyError) as error:
                if existing:
                    held.let_go(button, only=hands)
                raise Refused("INPUT_RESULT_UNKNOWN", "输入服务没有确认操作，先检查画面再决定是否继续", completed=i) from error
            finally:
                if channel and held.proxies.get((hands, button)) is not channel:
                    channel.close()
                    channel = None

    def on_screen(self, hands, card, by, x, y, run, guarded, holding, passed_on, moved, presses, sights=(), until=None, proxy=None, size=None):
        """Act at a point of a window on the agent screen itself: only when it is this card (or a dialog or menu of it)
        that is on top there. `moved`: nothing opens because of it; `presses`: a button goes down. `sights`: what places of
        it must show, looked at once the window is where it will be, the last of it with the X server held (Missed). `size`: the window's
        when the point in it was looked up."""
        card = self.deck.find(card.id)
        if size is not None and by == "agent" and card.size != size:
            raise Resized()
        sx, sy = self.reach(hands, card, x, y)
        top = hands.top_at(sx, sy)
        parted = self.part_shield(hands, card, top) if by == "agent" and guarded and hands.is_shield(top) and \
            self.staged_now(card) else None
        try:
            told = self.told(sights, until)
            with held_server(hands):
                cur = self.deck.find(card.id)
                cur_ox, cur_oy = hands.origin(cur.wid)
                if cur.size != card.size or (cur_ox + int(x), cur_oy + int(y)) != (sx, sy):
                    raise Missed(again=True)                # window moved/resized while waiting before server grab (#4)
                top = hands.top_at(sx, sy)
                if guarded and top not in self.windows_of(cur):
                    if hands.is_shield(top) and self.mode(cur) == "agent":
                        if by == "agent":         # its own window's cover came up since the look: put aside with the next try
                            raise Away(Refused("NOT_ON_STAGE", "这个窗口没有换到前面来，什么也没有送进去"))
                        self.hint(cur)
                        raise Refused("AGENT_HOLDS", "Agent 正在操作这个窗口，先点「我来操作」", holder=cur.holder,
                                      acting=self.acting(cur))
                    raise Away(Refused("COVERED", "这个位置上面有另一个窗口，什么也没有送进去", on_top=self.on_top(hands, top)))
                if sights:
                    self.seen(hands, (cur_ox, cur_oy), sights, told)
                if not moved:
                    self.deck.touch(cur, by, (sx, sy) if presses else None)
                if proxy:
                    self.allow(cur, by)
                    if cur.wid != card.wid or cur.dir != card.dir:
                        raise Missed(False)
                    patches = self.proxy_patches(hands, (cur_ox, cur_oy), cur, sights, x, y)
                else:
                    hands.move(sx, sy)
                    run()
                    hands.d.sync()
            if proxy:
                self.send_guarded(hands, cur, by, x, y, proxy, patches)
            else:
                passed_on()
        finally:
            if parted is not None:
                self.parted[card.id] = parted
            if card.id in self.parted and not holding():
                self.join_shield(hands, card)

    def in_nested(self, hands, x, y, run, sights=(), until=None, size=None):
        """Act at a point of a nested screen (its root is the card's picture, point for point)."""
        told = self.told(sights, until)
        with held_server(hands):
            g = hands.root.get_geometry()
            if size is not None and (g.width, g.height) != tuple(size):
                raise Missed(again=True) if sights else Resized()
            if sights:
                self.seen(hands, (0, 0), sights, told)
            hands.move(x, y)
            run()
            hands.d.sync()

    def told(self, sights, until):
        """What the elements say of each sight (True, or None where they cannot tell), within what is left of `until`: asked
        before the X server is held (the program answers them). Missed where they say it is another one."""
        told = []
        for sight in sights:
            verdict = None
            if sight.about is not None and until is not None:
                verdict = sight.about(max(0.0, until - time.monotonic()))
            if verdict is False:
                raise Missed()
            told.append(verdict)
        return told

    def seen(self, hands, origin, sights, told):
        """With the X server held: verify every sight, including dispatch-time pixel evidence even when elements matched (#3)."""
        for sight, verdict in zip(sights, told):
            if verdict is False:
                raise Missed(sight.again)
            if sight.judge is not None:
                got = self.screen_part(hands, origin, sight)
                if got is None or not sight.judge(*got):
                    raise Missed(sight.again)

    @staticmethod
    def screen_part(hands, origin, sight):
        """(picture, its top left in the card's own pixels) of the screen around a sight's place: what is shown there now."""
        from PIL import Image
        from Xlib import X
        g = hands.root.get_geometry()
        hx, hy = sight.half
        box = card_view.clip((origin[0] + int(sight.x) - hx, origin[1] + int(sight.y) - hy, 2 * hx, 2 * hy),
                             (g.width, g.height))
        if box is None:
            return None
        raw = hands.root.get_image(box[0], box[1], box[2], box[3], X.ZPixmap, 0xFFFFFFFF).data
        if len(raw) != box[2] * box[3] * 4:
            return None
        return Image.frombytes("RGB", (box[2], box[3]), raw, "raw", "BGRX"), (box[0] - origin[0], box[1] - origin[1])
    def part_shield(self, hands, card, wid):
        """The shield keeps the user's hand off a window the agent holds; for the agent's own it steps aside. The tiler
        is told to leave it there for that long (it puts it back on top with every pass). It stays aside until the
        window manager has passed the click on (Hands.passed_on): what it passes on goes to whatever is on top then."""
        from Xlib import X
        shield = hands.d.create_resource_object("window", wid)
        parent = shield.query_tree().parent.id
        if parent not in (card.frame, hands.root.id):
            raise Refused("CHANGED", "窗口框架已改变，请重新查看画面")
        stage.write_json(stage.hand_path(), {"wid": card.wid, "until": time.time() + HAND})
        try:
            if parent == card.frame:
                # Keep the focus window mapped. The frame clips the parked child.
                shield.configure(x=-32768)
            else:  # paired with an older tiler
                shield.configure(stack_mode=X.Below)
            hands.d.sync()
            return shield
        except Exception:
            stage.write_json(stage.hand_path(), {})
            raise

    def join_shield(self, hands, card):
        from Xlib import X
        try:
            shield = self.parted.pop(card.id)
            if shield.query_tree().parent.id == hands.root.id:
                shield.configure(sibling=hands.d.create_resource_object("window", card.frame), stack_mode=X.Above)
            else:
                shield.configure(x=0, y=0, stack_mode=X.Above)
            hands.d.sync()
        except Exception:  # noqa: BLE001 - the tiler puts it back with its next pass
            pass
        finally:
            stage.write_json(stage.hand_path(), {})

    def reach(self, hands, card, x, y):
        """Where a point of the card lies on the screen. A window of the user's that is larger than the stage (it is as
        large as the panel shows it) is moved, if need be, so that the point is on the screen."""
        ox, oy = hands.origin(card.wid)
        if card.owner == "user" and card.room:
            x0, y0, x1, y1 = card.room
            nx, ny = shifted(ox, x, card.box[2], x0, x1), shifted(oy, y, card.box[3], y0, y1)
            if (nx, ny) != (ox, oy):
                self.shift(hands, card, nx, ny)
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    ox, oy = hands.origin(card.wid)
                    if (ox, oy) == (nx, ny):
                        break
                    time.sleep(0.004)
        g = hands.root.get_geometry()
        sx, sy = ox + int(x), oy + int(y)
        if not (0 <= sx < g.width and 0 <= sy < g.height):
            raise Refused("OUTSIDE", "这个位置不在 Agent 屏幕上", size=list(card.size))
        return sx, sy

    def shift(self, hands, card, x, y):
        from Xlib import X, protocol
        atom = hands.d.intern_atom("_NET_MOVERESIZE_WINDOW")
        flags = 10 | 1 << 8 | 1 << 9 | 2 << 12                    # the window itself at x, y; asked by the user's hand
        message = protocol.event.ClientMessage(window=card.wid, client_type=atom, data=(32, [flags, x & 0xFFFFFFFF,
                                                                                            y & 0xFFFFFFFF, 0, 0]))
        hands.root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        hands.d.sync()


    # ---- acting on a frozen picture ------------------------------------------------------------------------------------
    def on_still(self, card, still, end_still, request, held, by, action, button):
        """Act at a place of a frozen page (and both ends of a drag): the window takes the still's size if it is the
        user's and has another one by now, and nothing is sent unless it shows there what the still shows.

        Every step that commits is looked at right before it goes, with the hands in hand, once the window is where it
        will be (Aim): the press (the place, and a drag's end), each batch of the wheel, a drag's release. Found once
        and forgotten, a drop went where the still never showed it (Codex reviews screens1 and screens2). What a drag's
        release must find depends on what it is (`gesture`): a "drop" (what core asks) only its end as the end's still
        shows it, under what the drag brings along, never what was taken up at its start (a preview over another target
        is no target: screens2, 4); a "pan" what it took up, now at its end; a "draw" nothing more (the stroke is drawn
        as it goes, its end was looked at before the press). A device's window does all of a gesture when the button
        comes up: both ends must show what they showed, and the device must be one that can be told to forget it."""
        ref = still or end_still
        width, height = ref.size
        gesture = request.get("gesture") or "drop"
        if gesture not in GESTURES:
            raise Refused("BAD_REQUEST", f"不认识的拖动方式：{gesture}")
        start_wanted = None
        x = y = None
        if still is not None:
            x, y = self.place(card, request, (width, height))
            if not (0 <= x < width and 0 <= y < height):
                raise Refused("OUTSIDE", "这个位置不在画面里", size=[width, height])
            start_wanted = card_view.patch(still.image, x, y)
        end_path = None
        end_wanted = None
        if action == "drag" and end_still is not None:
            ew, eh = end_still.size
            end_path = self.way_points(card, request, (ew, eh))
            ex, ey = end_path[-1]
            if not (0 <= ex < ew and 0 <= ey < eh):
                raise Refused("OUTSIDE", "拖动终点不在画面里", size=[ew, eh])
            end_wanted = card_view.patch(end_still.image, ex, ey)
        dragged = action == "drag" and end_still is not None
        device = device_card.hosted(card)
        if dragged and device and not device_card.calls_off(card):
            raise Refused("CANNOT_CALL_OFF", "这个设备窗口不能在半路取消拖动，对着定格画面的拖动没有做：先重新打开这个设备窗口",
                          card=card.id)
        before = card.size
        resized = before != (width, height)
        if resized:
            if card.owner != "user":
                raise Refused("CHANGED", "窗口的大小已经变了，和定格的画面对不上", size=list(card.size), still=[width, height])
            self.resizer(card, width, height, hold=True)     # held until the act is done (agent_screens: watched stage)

        def start_there(deadline=None):
            now = self.deck.find(card.id)
            return now.size == still.size and self.still_there(now, still, start_wanted, x, y, deadline=deadline)

        def end_there(deadline=None):
            now = self.deck.find(card.id)
            return now.size == end_still.size and self.still_there(now, end_still, end_wanted, *end_path[-1],
                                                                   deadline=deadline)

        try:
            deadline = time.monotonic() + (2.5 if resized else STILL_WAIT)
            while True:
                if (still is None or start_there(deadline)) and (not dragged or end_there(deadline)):
                    break
                if time.monotonic() > deadline:
                    now = self.deck.find(card.id)
                    raise Refused("CHANGED", "窗口里这个位置已经和定格的画面不一样了，什么也没有送进去", size=list(now.size),
                                  still=[width, height])
                time.sleep(0.05)
            now = self.deck.find(card.id)
            if still is None:
                if self.named(request) is not None:
                    x, y = self.about.spot(now, self.named(request))[0]
                else:
                    x, y = self.place(now, request)
            plain = {k: v for k, v in request.items() if k not in ("still", "to_still", "unit", "gesture")}
            if action == "drag":
                plain["to"] = [list(point) for point in (end_path if end_path is not None else self.way_points(now, request))]
            same = lambda a, b: not card_view.differs(a, b)   # noqa: E731
            kept = lambda a, b: card_view.kept(a, b, colour=42)   # noqa: E731 - empty highlighted drop zones (#11)
            press, release, places = [], [], []
            if still is not None:
                press.append(self.sight(card, still, x, y, x, y, same, mode="same"))
                places.append((still, start_wanted, x, y))
            if dragged:
                ex, ey = end_path[-1]
                press.append(self.sight(card, end_still, ex, ey, ex, ey, same, mode="same"))
                places.append((end_still, end_wanted, ex, ey))
                fresh = self.fresh_sight(card)
                if device:                          # nothing reached the device yet: both ends as they were
                    release = [fresh] + press
                elif gesture == "pan" and still is not None:
                    release = [fresh, self.sight(card, still, x, y, ex, ey, same, mode="same")]
                elif gesture != "draw":             # a drop (or a pan with nothing seen where it starts)
                    release = [fresh, self.sight(card, end_still, ex, ey, ex, ey, kept, mode="kept")]
            aim = Aim(press=press, release=release, back=(x, y), calls_off=dragged and device, places=places)
            aim.drawing = dragged and not device and gesture == "draw"
            answer = self.pointer({**plain, "x": x, "y": y}, held, aim)
            return {**answer, "still": ref.id}
        finally:
            if resized:
                self.resizer(card, *before, hold=False)

    def sight(self, card, still, sx, sy, x, y, test, mode="same"):
        """A Sight at (x, y) of the card for what `still` shows at (sx, sy): by the elements where the still's page tells
        them (the same one there now: About.same_at), else by the pixels, `test(the still's, the screen's)`."""
        page = still.page
        about = None
        if self.about is not None and page is not None and page["accessible"]:
            def about(left):
                return self.about.same_at(self.deck.find(card.id), page, sx, sy, at=(x, y), seconds=left)
        image = still.image
        dx, dy = int(sx) - int(x), int(sy) - int(y)

        def judge(there, at):
            box = card_view.clip((at[0] + dx, at[1] + dy, there.width, there.height), image.size)
            if box is None:
                return False
            ox, oy = box[0] - dx - at[0], box[1] - dy - at[1]
            return test(image.crop((box[0], box[1], box[0] + box[2], box[1] + box[3])),
                        there.crop((ox, oy, ox + box[2], oy + box[3])))

        s = Sight(x, y, judge, about)
        s.expect = (card_view.clip((int(sx) - PATCH, int(sy) - PATCH, 2 * PATCH, 2 * PATCH), image.size), image, still.at, mode)
        return s

    def fresh_sight(self, card):
        """A Sight that holds a step back until the picture of a window whose host draws only now and then (a mirror, a
        device) is one drawn after this moment, within what is left (screen_feed.renewed); of any other, nothing."""
        def about(left):
            if self.renewed is None or self.renewed(self.deck.find(card.id), time.time(), left):
                return None
            return False
        return Sight(0, 0, None, about)

    def still_there(self, card, still, wanted, x, y, deadline=None):
        """Whether the window shows at a place what a still shows there: the same element, where the program says what
        its elements are (asked when the still was taken with its page, and now), else the same picture."""
        page = still.page
        same = None
        if page is not None and page["accessible"] and self.about is not None:
            same = self.about.same_at(card, page, x, y, deadline=deadline)
            if same is False:
                return False
        if card_view.differs(wanted, card_view.patch(self.look(card), x, y)):
            return False
        if same is True or card.kind != "web":
            return True
        # A canvas and its enclosing frame share an accessible name. Two
        # immediate reads can also share a single paint. Sample again outside
        # the server grab, on the same budget. Once movement is observed,
        # never wait for a coincidental match later in the animation.
        if deadline is not None and time.monotonic() + SETTLE >= deadline:
            raise Refused("CHANGED", "未能及时确认网页画面稳定，请重新定格")
        time.sleep(SETTLE)
        now = self.deck.find(card.id)
        if (now.size != still.size or card_view.differs(wanted, card_view.patch(self.look(now), x, y))
                or (deadline is not None and time.monotonic() >= deadline)):
            raise Refused("CHANGED", "网页的这个位置仍在变化，请重新定格")
        return True

    # ---- keys and text ---------------------------------------------------------------------------------------------
    def keyboard(self, request, held, before=None, tell=True):
        """`before(hands)`: asked right before the key goes in, with the hands (and, on the agent screen, the X server)
        held; it may refuse. `tell`: what the user did is remembered as keys (a paste says what it was itself)."""
        by = "agent" if request.get("by") == "agent" else "user"
        try:
            with self.at_work(request.get("card"), by):
                return self.keys(request, held, by, before, tell)
        except Exception:
            # a key that is let go of comes up whatever became of the window; one that went down for what failed, too
            if request["op"] == "key" and request.get("action") in ("press", "release"):
                held.let_go(symbol=key_of(str(request.get("key") or " "))[1])
            raise

    def keys(self, request, held, by, before=None, tell=True):
        card = self.deck.find(request.get("card"))
        self.allow(card, by)
        if request["op"] == "text" or request.get("action") != "release":
            self.mirror_shown(card, by)
        hands, nested_screen = self.way(card, by)
        if card.display and not nested_screen and (request["op"] == "text" or request.get("action", "tap") == "tap"):
            # From inside: any script (see above), and a key that is down for a moment comes up there, whatever has the outer keyboard by then
            hands, nested_screen = self.hands_of(card.display, own=False), True
            self.person(card)
        if request["op"] == "text":
            text = request.get("text")
            if not isinstance(text, str) or not text:
                raise Refused("BAD_REQUEST", "没有要输入的文字")
            text = text.replace("\r\n", "\n")
            if len(text) > MOST_TEXT:
                raise Refused("TOO_LONG", f"一次最多输入 {MOST_TEXT} 个字，用粘贴", limit=MOST_TEXT)
            self.goes_on(card)
            self.type(hands, held, card, by, nested_screen, text)
        else:
            self.press(hands, held, card, by, nested_screen, request, before)
        if nested_screen:
            self.ask_stage(card, by, again=5.0)
        elif by == "user":
            self.at_it(card, held.holds(hands))
        self.deck.acted(card, by, done="typed" if puts_in(request) else None)
        self.note(card, by, request["op"], again=0.0)
        if by == "user" and tell:
            self.typed(card, request)
        return {"ok": True, "size": list(card.size)}

    def keys_to(self, hands, held, card, by, nested, prepare, what, before=None):
        """Run what `prepare()` gives (with the hands' lock held) while this card has the keyboard and nothing can take
        it away. `before(hands)` is asked right before."""
        from Xlib import X
        ask = before or (lambda hands: None)

        def act():
            run = prepare()
            if nested:
                ask(hands)
                run()
                hands.d.sync()
            elif by == "agent":
                if not self.staged_now(card):
                    raise Away(Refused("NOT_ON_STAGE", "这个窗口没有换到前面来，什么也没有送进去"))
                # One hold of the X server from the look to the keyboard's way back: what the person types meanwhile (in the
                # Agent 屏幕 window: x11vnc's requests) waits in the X server, and comes, as it was typed, where the keyboard
                # is when it is back, with their own Shift and their own held keys: nothing of theirs is read, kept or typed
                # again (Codex review screens2, 1-3). Chrome asks the page first and acts on a shortcut afterwards, if it still
                # has the keyboard: taken away at once, five of eight reloads were lost and told as done (2026-12-14).
                guard_until = time.time()
                with held_server(hands):
                    ask(hands)                  # a refusal leaves the keyboard where it was (Codex on pull request 62)
                    why = hands.foreign_keys({code for held_ in list(self.helds)
                                              for code, _ in list(held_.keys.get(hands, {}).values())}, card)
                    if why == "grabbed":
                        raise Away(Refused("KEYBOARD_TAKEN", "另一个程序正占着键盘（比如开着的菜单），什么也没有送进去"))
                    if why == "down":
                        raise Away(Refused("KEYS_DOWN", "有人正按着键，什么也没有送进去：等松开再试"))
                    told = hands.d.get_input_focus()
                    before = getattr(told.focus, "id", told.focus) or 0
                    # A dialog that is to be answered first has the keyboard, as for a person: typed at the window behind it, a file's
                    # name went nowhere and was told as typed (2026-12-24).
                    to = next((e.modal for e in reversed(self.deck.find(card.id).extras) if e.modal), card.wid)
                    window = hands.d.create_resource_object("window", to)
                    try:
                        window.change_attributes(event_mask=X.FocusChangeMask | X.StructureNotifyMask)
                    except Exception:  # noqa: BLE001
                        pass
                    window.set_input_focus(X.RevertToParent, X.CurrentTime)
                    try:
                        if getattr(hands.d.get_input_focus().focus, "id", 0) != to:
                            raise Away(Refused("NO_FOCUS", "键盘没有交到这个窗口，什么也没有输入"))
                        self.deck.touch(card, by)
                        run()
                        hands.d.sync()
                        if what == "key":
                            time.sleep(KEYS_LAND)
                    finally:
                        give_back(hands, before, told.revert_to)
                    guard_until = time.time()
                if what == "key":
                    self.reclaim(hands, card, before, told.revert_to, guard_until)
            else:
                with held_server(hands):
                    if hands.focus_top()[0] not in self.windows_of(self.deck.find(card.id)):
                        raise Away(Refused("NO_FOCUS", "键盘没有交到这个窗口，什么也没有输入"))
                    self.deck.touch(card, by)
                    ask(hands)
                    run()
                    hands.d.sync()
        self.when_there(hands, held, card, by, act, what, None if nested else lambda deadline: self.keyboard_there(
            hands, card, by, deadline))

    def _human_took_over(self, card_id, since):
        try:
            c = self.deck.find(card_id)
        except Refused:
            return True
        # A card's cached holder may lag an explicit handover. Never resume an old shortcut's
        # focus recovery after control moved away, including a pause or unreadable control file.
        if c.mode == "human" or (c.dir and self.mode(c) != "agent"):
            return True
        if c.dir:
            p = read_json(Path(c.dir) / "person.json")
            if isinstance(p, dict) and float(p.get("ts") or 0) > since:
                return True
        return False

    def reclaim(self, hands, card, before, revert, since=0.0):
        """After an agent's shortcut, keep focus reclaimed from child/dialog CurrentTime steals even past 0.15 s (#2),
        stopping immediately if a human explicitly takes over."""
        mine = self.windows_of(card)
        try:
            mine |= self.windows_of(self.deck.find(card.id))
        except Refused:
            pass

        def check_once():
            if self._human_took_over(card.id, since):
                return "human"
            now = getattr(hands.d.get_input_focus().focus, "id", None)
            if now is None or now == before or not hands.owned(now, mine):
                return False
            with held_server(hands):
                if self._human_took_over(card.id, since):
                    return "human"
                now = getattr(hands.d.get_input_focus().focus, "id", None)
                if now is not None and now != before and hands.owned(now, mine):
                    give_back(hands, before, revert)
                    return True
            return False

        deadline = time.monotonic() + RECLAIM
        reclaimed = False
        while time.monotonic() < deadline:
            time.sleep(0.01)
            res = check_once()
            if res == "human":
                return
            if res is True:
                reclaimed = True

        # Keep protecting against delayed (> 0.15s) child/dialog focus steals asynchronously without blocking caller.
        if not reclaimed:
            def tail():
                end = time.monotonic() + 0.5
                while time.monotonic() < end:
                    time.sleep(0.025)
                    try:
                        with hands.lock:
                            if hands.d is None or check_once() in ("human", True):
                                return
                    except Exception:  # noqa: BLE001
                        return
            threading.Thread(target=tail, daemon=True).start()

    def keyboard_there(self, hands, card, by, deadline):
        """Wait until the card is on the stage and, for the user, has the keyboard (an agent's keys bring it along)."""
        self.on_stage(card, by, lambda: self.staged_now(card), deadline)
        deadline, asked = min(deadline, time.monotonic() + FOCUS_WAIT), 0.0
        while by == "user":
            with hands.lock:
                if hands.focus_top()[0] in self.windows_of(self.deck.find(card.id)):
                    return
                if time.monotonic() > deadline:
                    raise Refused("NO_FOCUS", "键盘没有交到这个窗口，什么也没有输入")
                if time.monotonic() - asked > 0.3:
                    asked = time.monotonic()
                    self.activate(hands, card)
            time.sleep(0.02)

    def activate(self, hands, card):
        from Xlib import X, protocol
        message = protocol.event.ClientMessage(window=card.wid, client_type=hands.d.intern_atom("_NET_ACTIVE_WINDOW"),
                                               data=(32, [2, X.CurrentTime, 0, 0, 0]))
        hands.root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        hands.d.sync()

    def press(self, hands, held, card, by, nested, request, before=None):
        """One key or chord ("ctrl+shift+Left"): pressed and let go, or only pressed, or only let go."""
        name, action = str(request.get("key") or ""), request.get("action", "tap")
        if action not in ("tap", "press", "release"):
            raise Refused("BAD_REQUEST", f"不认识的动作：{action}")
        if not name or len(name) > 80:
            raise Refused("BAD_REQUEST", "没有说按哪个键")
        names, symbol = key_of(name)
        names += listed(request.get("modifiers"))
        if symbol is None:
            raise Refused("BAD_REQUEST", f"不认识的按键：{name}")
        keys = held.keys.setdefault(hands, {})
        with hands.lock:
            if symbol in keys and action != "tap":         # it is down already
                if action == "release":                    # it comes up, wherever the keyboard went meanwhile
                    held.let_go(symbol=symbol, only=hands)
                else:
                    self.allow(self.deck.find(card.id), by)
                    keys[symbol] = (keys[symbol][0], time.monotonic())
                    held.taps.discard((hands, symbol))
                return
        if action == "release":
            return
        self.goes_on(card)

        def prepare():
            code, shifted_key = hands.code(symbol)
            codes = hands.modifiers(names)
            if shifted_key and not any(MODIFIERS.get(n.lower()) == "Shift_L" for n in names):
                codes = hands.modifiers(["shift"]) + codes
            if (nested or by == "user") and len(name) == 1:
                hands.locked()                       # (as for text)

            def run():
                if not nested and by == "agent" and action != "release" and hands.grabbed_shortcut(codes, code):
                    raise Refused("KEY_GRABBED", "这个快捷键已经被别的程序或窗口管理器截走了，没有发出",
                                  card=card.id, key=name)
                if action == "tap" and (nested or by == "user") and not codes:      # (an agent's goes in while it has the keyboard for a moment: keys_to)
                    return held.down(hands, card, by, symbol, code, tap=True)
                with hands.chord(codes):
                    if action == "tap":
                        hands.key(code, True)
                        hands.key(code, False)
                    else:
                        held.down(hands, card, by, symbol, code)
            return run
        self.keys_to(hands, held, card, by, nested, prepare, "key", before)
        if action == "tap":
            held.up_after(hands, symbol, wait=by == "agent")

    def whole_keyboard(self, request):
        """The legacy whole-screen protocol follows focus. Share the card keyboard's
        map, lock and press ledger. Never clear a person's held modifiers."""
        from Xlib import X
        text = request.get("text")
        typing = request["op"] == "text"
        if typing:
            if not isinstance(text, str) or len(text) > 2000 or any(
                    char_keysym(c) is None or 0xD800 <= ord(c) <= 0xDFFF for c in text):
                raise ValueError("text")
        else:
            name = request.get("key")
            if not isinstance(name, str) or not name or len(name) > 64 or any(c.isspace() for c in name):
                raise ValueError("key")
            names, symbol = key_of(name)
            if symbol is None:
                raise ValueError("key")

        hands = self.hands_of()
        with hands.lock:
            hands.ready()
            focus = hands.d.get_input_focus().focus

            def check():
                if hands.d.get_input_focus().focus != focus:
                    raise Refused("FOCUS_CHANGED", "键盘焦点已经改变，已停止输入")
                if any(kind == "key" for kind, _ in down_now(hands.d)):
                    raise Refused("KEYS_DOWN", "有人正按着键，等松开再试")
                if typing and hands.root.query_pointer().mask & X.LockMask:
                    raise Refused("CAPS_LOCK", "请先关闭大写锁定再输入文字")

            def chord():
                codes = hands.modifiers(names)
                code, shifted = hands.code(symbol)
                if shifted and not any(MODIFIERS.get(n.lower()) == "Shift_L" for n in names):
                    codes = hands.modifiers(["shift"]) + codes

                def run():
                    for c in dict.fromkeys([*codes, code]):
                        hands.key(c, True)
                    for c in reversed(dict.fromkeys([*codes, code])):
                        hands.key(c, False)
                return run

            batches = self.text_batches(hands, text, clear_caps=False) if typing else [(chord, [symbol])]
            for prepare, part in batches:
                check()
                run = prepare()
                with held_server(hands):
                    check()
                    hands.news()
                    if hands.stale:
                        raise Refused("KEYMAP_CHANGED", "键盘布局已经改变，已停止输入")
                    before = hands.feed_down.copy()
                    try:
                        run()
                    except Exception:
                        hands.owed |= hands.feed_down - before
                        raise
                time.sleep(PER_KEY * len(part))

    def type(self, hands, held, card, by, nested, text):
        if by == "user" and len(text) == 1 and " " <= text <= "~":      # a key they pressed: W, A, S, D and the space bar of a game
            return self.press(hands, held, card, by, nested, {"key": text})
        typed = 0
        for prepare, part in self.text_batches(hands, text):
            try:
                self.keys_to(hands, held, card, by, nested, prepare, "text")
            except Refused as refused:
                if typed:
                    refused.facts["typed"] = typed            # so much of it is there: whoever types it again has it twice
                raise
            typed += len(part)
            time.sleep(PER_KEY * len(part))

    @staticmethod
    def text_batches(hands, text, clear_caps=True):
        """(what gives the way to type a piece of it, the piece: known once that was asked)."""
        symbols = [symbol for symbol in map(char_keysym, text) if symbol is not None]
        at = 0
        while at < len(symbols):
            part = []

            def prepare(at=at, part=part):
                hands.map()
                if clear_caps:
                    hands.locked()
                # The server, and the hands, are held only this long at a time. What has its keys goes in by the line: between two pieces the keyboard
                # is back where it was, and a file dialog that had just completed a folder's name took the next one for more of it ("/home/ann/openc",
                # "ode/…" made "opencodeode", four times of four: 2026-12-24).
                own = lambda symbol: 0x20 <= symbol <= 0x7E and symbol in hands.symbols and symbol not in hands.lent  # noqa: E731
                line = next((n for n, symbol in enumerate(symbols[at:at + LINE]) if not own(symbol)), min(LINE, len(symbols) - at))
                part[:] = symbols[at:at + max(16, line)]
                if any(symbol not in hands.symbols for symbol in part):
                    # as many characters as there are keys for at once; the map changes only between them
                    batch, fresh, room = [], set(), max(hands.room(), len(set(part)))
                    for symbol in symbols[at:at + 64]:
                        if symbol not in hands.symbols and symbol not in fresh:
                            if len(fresh) >= room:
                                break
                            fresh.add(symbol)
                        batch.append(symbol)
                    # what was typed with the keys lent before is read by now
                    time.sleep(max(0.0, hands.borrowed_at + BETWEEN - time.monotonic()))
                    hands.lend(batch)
                shift = hands.modifiers(["shift"])[0]
                codes = [hands.symbols[symbol] for symbol in part]

                def run():
                    for code, shifted_key in codes:
                        with hands.chord([shift] if shifted_key else []):
                            hands.key(code, True)
                            hands.key(code, False)
                    if any(symbol in hands.lent for symbol in part):
                        hands.borrowed_at = time.monotonic()
                return run
            yield prepare, part
            at += len(part)

    # ---- the clipboard ---------------------------------------------------------------------------------------------
    def clip_screen(self, card):
        """(the screen whose clipboard is the card's, its Xauthority)."""
        name, auth = card.display or self.display_name, self.auth if not card.display else ""
        info = card.info or {}
        if info.get("mirror") and isinstance(info.get("desktop"), str):
            # A program shown from the user's desktop (mirror_host.py) has its clipboard there (Codex on pull request 58).
            name, auth = info["desktop"], info.get("desktop_auth") if isinstance(info.get("desktop_auth"), str) else ""
        return name, auth

    def clip_lock(self, name):
        """Held while this feed changes a screen's clipboard: a paste's clipboard stays its own until its key went in."""
        with self.lock:
            return self.clip_locks.setdefault(name, threading.Lock())

    def mirror_shown(self, card, by):
        """A mirror card whose program put its window away in the tray (closed to the tray, as WeChat does): the card shows
        its last picture, and what is sent would be dropped by mirror_host.py while the feed said ok (2026-11-29, the user
        on the OpenCode Watch: select, 复制, "没有复制到"). The program's tray icon is asked to show the window, as a click
        on it would, and the request is refused in words the user reads where they are: it was aimed at a picture that
        was not there (a selection in it is gone too). Only the user's own requests ask the icon; an agent's is refused."""
        info = card.info or {}
        wid, desktop = info.get("desktop_window"), info.get("desktop")
        if not info.get("mirror") or not isinstance(wid, int) or not isinstance(desktop, str):
            return
        auth = info.get("desktop_auth") if isinstance(info.get("desktop_auth"), str) else ""
        try:
            d, _ = open_display(desktop, auth)
        except Exception:  # noqa: BLE001 - the desktop is not there: the mirror finds out
            return
        try:
            if desktop_tray.window_state(d, wid) != "withdrawn":
                return
            if by != "user":
                # An agent's request never asks the user's tray icon (and mirror_host.py would drop it): refused, said why.
                raise Refused("WINDOW_HIDDEN", "这个程序的窗口在电脑上收在托盘里，只有用户能把它打开", outcome="not_the_users")
            import card_open
            address = card_open.desktop_session().get("DBUS_SESSION_BUS_ADDRESS")
            outcome = desktop_tray.show_hidden(lambda: desktop_tray.window_state(d, wid), desktop_tray.pid_of(d, wid), address,
                                               f"{desktop}-{wid}")
        finally:
            d.close()
        name = str(info.get("program") or card.title or "这个程序")[:40]
        if outcome == "gone":
            return                                    # it closed: the card ends with it
        if outcome in ("shown", "shown_now"):
            raise Refused("WINDOW_WAS_HIDDEN", f"{name}刚才收在托盘里，已经把它打开了；这一下没有送进去，看一眼再操作",
                          outcome=outcome)
        raise Refused("WINDOW_HIDDEN", f"{name}收在托盘里，没能把它打开：在电脑上点托盘里它的图标再试", outcome=outcome)

    @staticmethod
    def not_for_agent(card, by):
        if (card.info or {}).get("mirror") and by == "agent":
            # The desktop's clipboard holds whatever the user copied anywhere (a password): not the agent's (audit).
            raise Refused("NOT_FOR_AGENT", "这个窗口是你桌面上的程序，它的剪贴板就是你整个桌面的剪贴板，Agent 不能读写", card=card.id)

    def check_clip_target(self, card, by, name, auth):
        # Another client can take the card or replace its display while we await the clipboard.
        current = self.deck.find(card.id)
        self.not_for_agent(current, by)
        self.allow(current, by)
        if current.wid != card.wid or self.clip_screen(current) != (name, auth):
            raise Refused("CHANGED", "等待剪贴板时窗口已变化，请重新确认")

    def clipboard(self, request):
        card = self.deck.find(request.get("card"))
        by = "agent" if request.get("by") == "agent" else "user"
        self.not_for_agent(card, by)
        name, auth = self.clip_screen(card)
        action = request.get("action", "get")
        which = "primary" if request.get("which") == "primary" else "clipboard"
        self.allow(card, by)
        if action == "get":
            text, cut = selected_text(name, auth, which, 3.0, MOST_SELECTED)
            return {"ok": True, "text": text[:1_000_000], **({"cut": True} if cut or len(text) > 1_000_000 else {})}
        if action != "set" or not isinstance(request.get("text"), str):
            raise Refused("BAD_REQUEST", "剪贴板：get，或 set 加 text")
        if len(request["text"]) > 1_000_000:
            raise Refused("TOO_LONG", "剪贴板最多 100 万字", limit=1_000_000)
        with self.clip_lock(name):
            self.check_clip_target(card, by, name, auth)
            if not card_paste.keep(name, auth, request["text"], which):
                raise Refused("NO_CLIPBOARD", "未能确认剪贴板已接收文字，请重新查看")
        return {"ok": True}

    # ---- pasting in one step (card_paste.py) -------------------------------------------------------------------------
    def paste(self, request, held):
        """The card's clipboard becomes exactly `text` and its program's paste key goes in, with nothing of this feed's
        changing that clipboard in between, and no key at all when somebody else took it first."""
        card = self.deck.find(request.get("card"))
        by = "agent" if request.get("by") == "agent" else "user"
        self.not_for_agent(card, by)                  # before anything: nothing of the desktop's clipboard is touched
        text = request.get("text")
        if not isinstance(text, str) or not text:
            raise Refused("BAD_REQUEST", "没有要粘贴的文字")
        if len(text) > card_paste.MOST:
            raise Refused("TOO_LONG", "一次最多粘贴 100 万字", limit=card_paste.MOST)
        if request.get("key") is not None and str(request["key"]).lower() not in card_paste.KEYS:
            raise Refused("BAD_REQUEST", "粘贴键只能是 ctrl+v、ctrl+shift+v 或 shift+Insert")
        if str(request.get("key") or "").lower() == "shift+insert" and request.get("primary") is not True:
            # Shift+Insert pastes PRIMARY in many programs (xterm: insert-selection(SELECT), SELECT = PRIMARY): what is
            # selected there would go in instead (Codex on pull request 62)
            raise Refused("BAD_REQUEST", "shift+Insert 在很多程序里贴的是 PRIMARY（选中的文字）：要用它就同时写 primary: true，"
                          "或者改用 ctrl+v / ctrl+shift+v", key="shift+Insert")
        self.allow(card, by)
        self.mirror_shown(card, by)
        classes, pid = self.window_facts(card)
        if pid is None and card.dir:                  # its program runs under its card's host
            host = read_json(Path(card.dir) / "host.json") or {}
            pid = host.get("pid") if isinstance(host.get("pid"), int) else None
        terminal = self.terminal(card, classes)
        key = card_paste.KEYS[str(request["key"]).lower()] if request.get("key") is not None else \
            "ctrl+shift+v" if terminal else "ctrl+v"
        facts = {"terminal": terminal}
        if terminal:
            state, shells, why = card_paste.brackets(pid) if pid else (None, [], "its program was not found")
            facts.update(bracketed="unknown" if state is None else state, shell=shells)
            if state is False and ("\n" in text or "\r" in text) and request.get("force") is not True:
                raise Refused("NO_BRACKETED_PASTE", "这个终端里的 shell 没有打开括号粘贴（bracketed paste）：多行文字贴进去，"
                              "每一行都会马上当成命令执行。只贴一行，或者先在 shell 里打开它（bash：bind 'set enable-bracketed-paste on'）",
                              card=card.id, why=why, **facts)
        name, auth = self.clip_screen(card)
        selections = ("CLIPBOARD", "PRIMARY") if request.get("primary") is True else ("CLIPBOARD",)
        wait = card_paste.READ_WAIT_MIRROR if (card.info or {}).get("mirror") else card_paste.READ_WAIT
        with self.clip_lock(name):
            self.check_clip_target(card, by, name, auth)
            try:
                offer = card_paste.Offer(name, auth, text, selections).own()
            except nested.Silent:
                raise Refused("NOT_RESPONDING", "这个程序没有反应", card=card.id) from None
            except card_paste.Lost as lost:
                raise Refused("CLIPBOARD_CHANGED", "另一个程序马上拿走了剪贴板，什么也没有按", card=card.id, reason=str(lost)) from None
            except Exception as error:  # noqa: BLE001 - its screen is not there
                raise Refused("NO_CLIPBOARD", "这个窗口的剪贴板连不上", card=card.id, reason=f"{type(error).__name__}: {error}"[:120]) from None
            look = None
            try:
                look = card_paste.Look(name, auth)
                # The selections the key may paste: Shift+Insert reads PRIMARY in some programs and CLIPBOARD in others
                # (Codex on pull request 62); the paste keys with Ctrl read CLIPBOARD
                watched = ("CLIPBOARD", "PRIMARY") if key == "shift+Insert" else ("CLIPBOARD",)

                def same(selection="CLIPBOARD"):
                    return selected_text(name, auth, selection.lower(), 1.0, len(text.encode()) + 16)[0] == text
                # A clipboard manager takes the clipboard back at once (with the same text): who has each one once it is
                # still, and only while that is exactly the text
                expected = {sel: look.settled(offer.window.id, lambda sel=sel: same(sel), sel) for sel in watched}
                if None in expected.values():
                    raise Refused("CLIPBOARD_CHANGED", "另一个程序马上把剪贴板换成了别的：什么也没有按", card=card.id, pressed=False)

                def still_ours(hands):
                    # Right before the key, with the hands held (and the agent screen's X server, where the key goes over the
                    # same screen as the clipboard): whose each selection is. The user's desktop is never held: asked there.
                    for sel in watched:
                        owner = getattr(hands.d.get_selection_owner(1 if sel == "PRIMARY" else hands.d.intern_atom(sel)), "id", 0) \
                            if hands.display_name == name else look.owner(sel)
                        if owner != expected[sel] or expected[sel] == offer.window.id and not offer.owns(sel):
                            raise Refused("CLIPBOARD_CHANGED", "按粘贴键之前，别的程序换掉了剪贴板：什么也没有按", card=card.id,
                                          pressed=False, selection=sel)
                    offer.arm()                     # what is read from now on was read after the key
                # Whose reads count: the program's own (its window's process and those under it), told by the screen
                # (X-Resource); a clipboard manager's read is not the paste (Codex on pull request 62)
                table = card_paste.processes()
                theirs = set(card_paste.below(pid, table)) if pid else None
                whose = {}

                def reads_now():
                    out = []
                    for read in offer.read_since_armed():
                        if read[2] not in whose:
                            whose[read[2]] = look.pid_of(read[2])
                        if read[3] not in [offer.atoms[sel] for sel in watched]:
                            continue
                        if theirs is None or whose[read[2]] is None:
                            out.append((read, "unattributed"))
                        elif whose[read[2]] in theirs:
                            out.append((read, "destination"))
                    return out
                self.keyboard({"op": "key", "card": card.id, "key": key, **({"by": "agent"} if by == "agent" else {})}, held,
                              before=still_ours, tell=False)
                deadline = time.monotonic() + wait
                kept = lambda: all(offer.owns(sel) and expected[sel] == offer.window.id for sel in watched)   # noqa: E731
                while not reads_now() and kept() and time.monotonic() < deadline:
                    offer.read.wait(max(0.0, min(0.1, deadline - time.monotonic())))
                    offer.read.clear()
                reads = reads_now()
                if not kept() and not any(by_whom == "destination" for _, by_whom in reads):
                    # Somebody else had a selection the key may paste after the key, and the program's own read of the
                    # feed's text was not seen: did each still hold exactly the text? (A read nobody can attribute may be
                    # a manager's.)
                    reads = []
                    if not all(same(sel) for sel in watched):
                        raise Refused("CLIPBOARD_CHANGED", "粘贴键已经按下，但程序读剪贴板之前别的程序换掉了它：贴进去的可能不是这段文字",
                                      card=card.id, pressed=True, key=key, **facts)
                    facts["kept_by"] = "another program"
                ending = time.monotonic() + 2.0
                while offer.sending and time.monotonic() < ending:      # a long text still going out in pieces
                    time.sleep(0.02)
            finally:
                if look is not None:
                    look.close()
                # From now on xclip keeps what the feed still owns, as "set" leaves it (it outlives this feed). Without
                # xclip the feed goes on handing it out until somebody else takes it.
                owned = [sel for sel in selections if offer.owns(sel)]
                if owned and all([card_paste.keep(name, auth, text, sel.lower(), expected=offer.window.id) for sel in owned]):
                    offer.gone.wait(1.0)
        if by == "user":
            self.remember(card, what="pasted", characters=len(text))
        self.note(card, by, "paste", again=0.0)
        names = {v: k for k, v in offer.atoms.items()}
        first = next((r for r in reads if r[1] == "destination"), reads[0] if reads else None)
        told = {"target": names.get(first[0][1]), "selection": names.get(first[0][3]), "read_by": first[1]} if first else {}
        return {"ok": True, "key": key, "read": bool(reads), **{k: v for k, v in told.items() if v}, **facts,
                **({"note": "粘贴键按下了，但没有看到这个程序来读剪贴板（它可能不用这个键粘贴）"} if not reads and "kept_by" not in facts else {}),
                "size": list(card.size)}

    @staticmethod
    def terminal(card, classes):
        """Whether a card's program is a terminal: by its desktop entry, its program's name, the WM_CLASS of its windows."""
        if card.kind == "web":
            return False
        info = card.info or {}
        return card_paste.is_terminal_name(info.get("app"), info.get("argv0"), (card.program or {}).get("name"), *classes) \
            or "TerminalEmulator" in card_paste.entry_categories(info.get("app"))

    def window_facts(self, card):
        """(the WM_CLASS names of the card's program's windows, the process of the first that says it) on the screen they
        are on: the user's desktop for a mirror, the card's own screen, or the agent screen."""
        info = card.info or {}
        if info.get("mirror") and isinstance(info.get("desktop"), str):
            name, auth, wids = info["desktop"], info.get("desktop_auth") or "", [info.get("desktop_window")]
        elif card.display and card.display != self.display_name:
            name, auth, wids = card.display, "", None
        else:
            name, auth, wids = self.display_name, self.auth, [card.wid]
        try:
            d = open_display(name, auth)[0] if auth else nested.connect(name, 1.0)
        except Exception:  # noqa: BLE001 - it closed, or stands still
            return [], None
        try:
            from Xlib import X
            d.set_error_handler(lambda *_: None)
            pid_atom = d.intern_atom("_NET_WM_PID")
            if wids is None:                         # the program's windows on its own screen
                root = d.screen().root
                listed = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
                wids = list(listed.value)[:200] if listed is not None else []
                level = [root]
                for _ in range(3 if not wids else 0):  # no window manager says which: three levels down (frames)
                    level = [c for w in level for c in w.query_tree().children[:100]][:400]
                    wids.extend(c.id for c in level)
            classes, pid = [], None
            for wid in wids:
                if not isinstance(wid, int) or not wid:
                    continue
                w = d.create_resource_object("window", wid)
                try:
                    cls = w.get_wm_class()
                    got = w.get_full_property(pid_atom, X.AnyPropertyType)
                except Exception:  # noqa: BLE001 - gone
                    continue
                if cls:
                    classes.extend(cls)
                    if pid is None and got is not None and len(got.value):
                        pid = int(got.value[0])
            return classes, pid
        except Exception:  # noqa: BLE001 - it stands still, or closed
            return [], None
        finally:
            nested.close(d)

    # ---- what the user did, for whoever gets the window next ---------------------------------------------------------
    def remember(self, card, **deed):
        with self.lock:
            rows = self.deeds.setdefault(card.id, [])
            last = rows[-1] if rows else None
            now = time.time()
            same = last is not None and last["what"] == deed["what"] and now - last["until"] < RUN.get(deed["what"], 0) and \
                all(last.get(k) == deed.get(k) for k in ("direction", "key", "button"))
            if same and deed["what"] in ("scroll", "typed", "key", "shortcut"):
                for count in ("ticks", "characters", "times"):
                    if count in deed:
                        last[count] += deed[count]
                last["until"] = now
                return None
            rows.append({**deed, "at": now, "until": now})
            del rows[:-MOST_DEEDS]
            for ident in [i for i in self.deeds if i not in self.deck.cards and i != card.id]:
                del self.deeds[ident]
            return rows[-1]

    def did(self, card, action, x, y, button, request, size=None):
        width, height = size or card.size
        place = {"x": round(x / max(1, width), 4), "y": round(y / max(1, height), 4)}
        if action == "scroll":
            down, right = self.ticks(request.get("amount", 0)), self.ticks(request.get("dx", 0))
            for count, way in ((down, "down" if down > 0 else "up"), (right, "right" if right > 0 else "left")):
                if count:
                    self.remember(card, what="scroll", direction=way, ticks=abs(count), **place)
        elif action in ("down", "click"):
            deed = self.remember(card, what="click", button={1: "left", 2: "middle", 3: "right"}.get(button, str(button)),
                                 **({"count": whole(request["clicks"], "clicks")} if request.get("clicks") else {}), **place)
            if deed is not None and self.about is not None:
                self.about.point_out(card, x, y, deed)
        elif action == "drag":
            self.remember(card, what="drag", **place)

    def typed(self, card, request):
        """That something was typed and how much, never what; a key that is no character and a shortcut by name."""
        if request["op"] == "text":
            deed = self.remember(card, what="typed", characters=len(request["text"]))
        else:
            name = str(request.get("key") or "")
            if request.get("action", "tap") == "release":
                return
            held = name.split("+")[:-1] if len(name) > 1 else []
            if any(MODIFIERS.get(h.lower()) in ("Control_L", "Alt_L", "Super_L") for h in held):
                deed = self.remember(card, what="shortcut", key=name, times=1)
            elif writes(key_of(name)[1]):              # also "shift+a", "altgr+q", "KP_5": a character is never told
                deed = self.remember(card, what="typed", characters=1)
            elif name.lower() in MODIFIERS:
                return
            else:
                deed = self.remember(card, what="key", key=name, times=1)
        if deed is not None and deed["what"] == "typed":
            with self.lock:                       # the field they clicked into before they typed
                click = next((d for d in reversed(self.deeds[card.id]) if d["what"] == "click"), None)
            deed["click"] = click
            if self.about is not None:
                self.about.field_out(card, deed)

    def deeds_of(self, card, since=0.0):
        with self.lock:
            rows = [dict(d) for d in self.deeds.get(card.id, ()) if d["until"] >= since]
        for row in rows:
            click = row.pop("click", None)
            into = click.get("on") if click and row["at"] - click["until"] < CLICKED_INTO else None
            if into and into.get("role") == "textbox":
                row["field"] = into
        return rows

    # ---- what others are told ----------------------------------------------------------------------------------------
    def note(self, card, by, action, again=TELL):
        """An agent's step through the feed is told like any agent's (activity.json: the bar, the recorder, the list): when it
        begins, while it goes on (every `again` seconds), when it is done."""
        if by == "agent" and card.dir and action != "move":
            words = {"click": "点击", "down": "按下", "up": "松开", "scroll": "滚动", "drag": "拖动", "key": "按键",
                     "text": "输入", "paste": "粘贴", "bring": "滚动", "choose": "选择", "leave": "选择", "back": "后退", "forward": "前进",
                     "reload": "重新加载", "address": "输入网址"}.get(action, action)
            now, (told, when) = time.monotonic(), self.noted.get(card.id, (None, -1e9))
            if told == words and now - when < again:
                return
            self.noted[card.id] = (words, now)
            try:
                stage.write_json(Path(card.dir) / "activity.json", {"op": words, "ts": time.time()})
            except OSError:
                pass

    def person(self, card):
        """Input that did not come over the outer screen was the user's (agent_recorder.py)."""
        if card.dir and card.source != "panel":
            try:
                stage.write_json(Path(card.dir) / "person.json", {"ts": time.time()})
            except OSError:
                pass

    # set by the feed: how a window of the user's gets a size, how a window's pixels are read, how the user takes one
    resizer = staticmethod(lambda card, width, height, hold=None: None)
    look = staticmethod(lambda card: None)
    taker = staticmethod(lambda card, how: None)


def shifted(start, at, length, low, high):
    """Where a window larger than the room low..high begins on one axis so that its point `at` lies in the room. It
    moves only for a point that is not visible, or is at the visible edge of a window that goes on beyond it; then it
    shows the window's end where that end and the point fit together, so that a menu opening there turns as it would
    at the window's own edge."""
    room = high - low
    if length <= room:
        return start
    here = start + at
    if low + MARGIN <= here < high - MARGIN:
        return start
    if low <= here < high and ((here < low + MARGIN and start >= low) or (here >= high - MARGIN and start + length <= high)):
        return start
    if at <= room * 0.6:
        return low
    if length - at <= room * 0.6:
        return high - length
    return round(low + room / 2 - at)
