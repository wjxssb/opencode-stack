"""Ordered keyboard and pointer transitions on one private, focused X11 client."""
import math
import time

from Xlib import X, XK
from Xlib.ext import xinput, xtest

from pointer_gesture import APART_S, PRESS_S, WM_S, Changed, Elsewhere, PrivatePointer, RawTransitions, move_to


BUTTONS = {"left": 1, "middle": 2, "right": 3}
WHEELS = {"up": 4, "down": 5, "left": 6, "right": 7}
ALIASES = {"ctrl": "Control_L", "control": "Control_L", "shift": "Shift_L", "alt": "Alt_L",
           "super": "Super_L", "cmd": "Super_L", "meta": "Alt_L"}
SHIFTS = ("Shift_L", "Shift_R")
LIMIT_S = 15                # of one gesture, beside the time its taps take
FIELDS = {"move": {"x", "y", "ms"}, "wait": {"ms"}, "wheel": {"direction", "amount"},
          "button_down": {"button"}, "button_up": {"button"}, "key_down": {"key"}, "key_up": {"key"}}
RAW = {xinput.RawKeyPress: ("key", True), xinput.RawKeyRelease: ("key", False),
       xinput.RawButtonPress: ("button", True), xinput.RawButtonRelease: ("button", False)}
NATIVE = {("key", True): X.KeyPress, ("key", False): X.KeyRelease,
          ("button", True): X.ButtonPress, ("button", False): X.ButtonRelease}


def integer(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def spelled_out(events):
    """The events of a quick step as they are sent. A press, a release or a turn of the wheel that names a place goes there first, and a button that
    is not named is the left one: so a click is written everywhere else, and the place was answered with an internal error (2026-12-23). Not for a
    gesture of sandbox_act: Core reads its events to know which kinds of input the person is asked about, and a release elsewhere is a drag."""
    out = []
    for event in events:
        op = event.get("op") if isinstance(event, dict) else None
        if op in ("button_down", "button_up"):
            event = {"button": "left", **event}
        if op in ("button_down", "button_up", "wheel") and ("x" in event or "y" in event):
            out.append({"op": "move", **{k: event[k] for k in ("x", "y") if k in event}})
            event = {k: v for k, v in event.items() if k not in ("x", "y")}
        out.append(event)
    return out


def compile_events(events, normalize_key=lambda key: key, *, initial=(), positioned=False, allow_held=False):
    """Validate the entire sequence before its first input. Key aliases share ownership."""
    if not isinstance(events, list) or not 1 <= len(events) <= 48:
        raise ValueError("A gesture needs 1 to 48 events.")
    held, plan = set(initial), []
    milliseconds = ticks = 0
    for item in events:
        if not isinstance(item, dict) or type(item.get("op")) is not str:
            raise ValueError("Each gesture event needs an op.")
        op = item["op"]
        if op not in FIELDS:
            raise ValueError(f"There is no event {op!r}: op is one of {', '.join(sorted(FIELDS))}.")
        if extra := sorted(set(item) - {"op"} - FIELDS[op]):
            raise ValueError(f"{op} takes {', '.join(sorted(FIELDS[op]))}, not {', '.join(extra)}." +
                             (" Its place is a move before it: {op: \"move\", x, y}." if {"x", "y"} & set(extra) and op != "wait" and "key" not in op else ""))
        event = dict(item)
        if op == "move":
            if any(type(item.get(k)) not in (int, float) or not math.isfinite(item[k]) for k in ("x", "y")):
                raise ValueError("move requires finite x and y in the supplied view.")
            positioned = True
        if op == "wait" or (op == "move" and "ms" in item):
            milliseconds += integer(item.get("ms"), 0, 3000, "ms")
        if op == "wheel" or op.startswith("button_"):
            if not positioned:
                raise ValueError("Move to a point from the supplied view before operating the mouse.")
        if op == "wheel":
            if type(item.get("direction")) is not str or item["direction"] not in WHEELS:
                raise ValueError("wheel direction must be up, down, left or right.")
            event["amount"] = integer(item.get("amount", 1), 1, 30, "amount")
            ticks += event["amount"]
        if op.endswith(("_down", "_up")):
            kind, action = op.split("_")
            value = item.get(kind)
            if type(value) is not str or not value or len(value) > 48:
                raise ValueError(f"{op} needs a {kind} name.")
            if kind == "button" and value not in BUTTONS:
                raise ValueError("button must be left, middle or right.")
            if kind == "key":
                if "+" in value or not value.isascii() or value.strip() != value:
                    raise ValueError("Use individual X key names. Combine them with key_down and key_up.")
                value = ALIASES.get(value.lower()) or normalize_key(value)
                event["key"] = value
            token = (kind, value)
            if (token in held) == (action == "down"):
                raise ValueError(f"{op} does not match the current pressed state of {value}.")
            if action == "down":
                held.add(token)
            else:
                held.remove(token)
        plan.append(event)
    if held and not allow_held:
        raise ValueError("Every press must have a matching release in the same gesture.")
    if milliseconds > 10_000 or ticks > 60:
        raise ValueError("One gesture permits ten seconds of timed actions and sixty wheel ticks.")
    return plan


class CompositePointer(PrivatePointer):
    def __init__(self, number, follows=False):
        """follows: a program may put the pointer elsewhere, and what is aimed at nothing goes on from there (check). Whoever has checked the place of a
        press before it is made does not."""
        super().__init__(number, 0)
        self.follows = follows
        self.held = {}
        self.last = {}              # of a key or a button: when it last went down or up, `timed` as it was then, and where the pointer was
        self.timed = 0              # how often the caller has said how long something takes
        self.codes = {}
        self.interrupted = False
        self.moved = False          # a mouse moved the pointer since this gesture last did
        self.aimed = None           # the last point this gesture went to: the pointer itself is elsewhere when the program puts it back
        self.receipt.update(events_completed=0, keyboard_downs=0, button_downs=0, wheel_ticks=0,
                            native_key_repeats=0, cleanup_releases=0, externally_changed=0)

    def initialize(self):
        super().initialize()
        self.raw = RawTransitions(self.display, (*RAW, xinput.RawMotion), include_flags=True)
        self.bounds = self.client_bounds()
        self.check()

    def drag_button_owned(self):
        return any(("button", code) in self.held for code in (1, 2, 3))

    def prepare(self, events):
        self.last = {k: v for k, v in self.last.items() if k not in self.held}
        physical, names = {code for kind, code in self.held if kind == "key"}, dict(self.codes)
        for event in events:
            if event["op"] == "move":
                self.visible((event["x"], event["y"]))
            if event["op"] not in ("key_down", "key_up"):
                continue
            name = event["key"]
            code = self.key_of(name)
            if not code:
                raise ValueError(f"No native keycode for {name} on this private display.")
            if event["op"] == "key_down":
                names.pop(name, None)           # (of the names of one key the last is the one it was last pressed by: held_keys)
            names[name] = code
            if event["op"] == "key_down" and self.shifted(name) and not physical & {self.key_of(k) for k in SHIFTS}:
                raise ValueError(f"{name} is typed with Shift held: a key_down of shift comes before it.")
            if event["op"] == "key_down":
                if code in physical:
                    raise ValueError("Two names refer to the same already pressed physical key.")
                physical.add(code)
            else:
                physical.remove(code)
        self.codes = names

    def held_keys(self):
        """The name of each key that is down: one for each, though it may have been called "W" and "w" before."""
        return list({code: name for name, code in self.codes.items() if ("key", code) in self.held}.values())

    def key_of(self, name):
        """The key that has this name, as a number: 0 for none."""
        return self.display.keysym_to_keycode(XK.string_to_keysym(name))

    def shifted(self, name):
        """Whether a key types this only while Shift is held, as "?" (question). Not said of a letter: "W" means the key."""
        sym = XK.string_to_keysym(name)
        code = self.display.keysym_to_keycode(sym)
        return len(name) > 1 and 0x20 < sym < 0x7f and self.display.keycode_to_keysym(code, 0) != sym == self.display.keycode_to_keysym(code, 1)

    def read_transitions(self, expected=None):
        found = False
        for code, evtype, flags in self.raw.drain():
            if evtype == xinput.RawMotion:
                self.moved = True
                continue
            kind, pressed = RAW[evtype]
            token = kind, code
            if kind == "key" and pressed and flags & xinput.KeyRepeat and token in self.held:
                self.receipt["native_key_repeats"] += 1
            elif (kind, code, pressed) == expected and not found:
                found = True
            else:
                if token in self.held:
                    del self.held[token]
                    self.receipt["externally_changed"] += 1
                self.interrupted = True
        return found

    def check(self, aimed=False):
        """aimed: what comes next goes to where the pointer was put (a press, the wheel, a drop, the next bit of a path). Keys and waits go on wherever a
        program has put it: a click by which a game took the mouse let go of itself after 40 of its 800 ms, and of the keys pressed meanwhile (2026-12-24)."""
        self.read_transitions()
        if self.interrupted:
            raise Changed("Another input source changed the gesture.")
        if not self.focus_matches() or self.client_bounds() != self.bounds:
            raise Elsewhere("The active client, keyboard focus or window geometry changed.")
        keymap = self.display.query_keymap()
        down = {("key", 8 * byte + bit) for byte, mask in enumerate(keymap) if mask
                for bit in range(8) if mask & (1 << bit)}
        pointer = self.root.query_pointer()
        down.update(("button", n) for n, mask in enumerate(self.mask, 1) if pointer.mask & mask)
        if down != {(kind, code) for kind, code in self.held if kind == "key" or code <= len(self.mask)}:       # (a wheel pushed sideways, 6 and 7, is in no mask)
            raise Changed("The current native key or button state does not belong to this gesture.")
        at = pointer.root_x, pointer.root_y
        if self.position is not None and (self.moved or self.position != at):
            # A mouse makes raw motion, wherever the pointer is by now; a program that puts the pointer somewhere makes none. One that looks around with
            # the mouse holds the pointer and puts it back to the middle after each move, and gets every press anyway; when a level ends it lets go and
            # puts it to where it had it from.
            taken = self.follows and self.holds(self.pressed())
            if self.moved if taken else self.position != at and (self.moved or aimed):
                raise (Changed if self.moved else Elsewhere)("The pointer moved independently during the gesture.")
            if taken or self.follows and self.aimed is None:            # (what was aimed at stays what it was: the press after it sees the difference)
                self.position = at

    def pressed(self):
        return any(kind == "button" for kind, _ in self.held)

    def transition(self, kind, code, pressed):
        """One press or release, under the server grab. False: it was sent and the server has not said so yet (`witness`)."""
        token = kind, code
        self.receipt.update(phase="UNKNOWN", input_dispatched="UNKNOWN")
        if pressed:
            if kind == "button" and code in (1, 2, 3) and not self.drag_button_owned():
                self.begin_drag_visibility()
            self.held[token] = True
        xtest.fake_input(self.display, NATIVE[kind, pressed], code)
        if self.read_transitions((kind, code, pressed)) and not self.interrupted:
            self.confirmed(kind, code, pressed)
            return True
        if kind != "button" or self.interrupted:
            raise Changed("The physical transition could not be independently attributed.")
        return False

    def witness(self, kind, code, pressed):
        """A window manager that looks at every click first (click to focus) keeps back the pointer's events until it has, and it cannot
        while the server is grabbed: the server's own record of what was sent is waited for without the grab. Nothing is sent twice."""
        until = time.monotonic() + WM_S
        while time.monotonic() < until and not self.interrupted:
            time.sleep(.002)
            with self.locked():
                if self.read_transitions((kind, code, pressed)) and not self.interrupted:
                    return self.confirmed(kind, code, pressed)
        raise Changed("The physical transition could not be independently attributed.")

    def confirmed(self, kind, code, pressed):
        if not pressed:
            self.held.pop((kind, code), None)
        if pressed:
            field = "keyboard_downs" if kind == "key" else "wheel_ticks" if code >= 4 else "button_downs"
            self.receipt[field] += 1
        self.receipt.update(phase="POST_INPUT", input_dispatched=True)

    def wait_checked(self, duration, authorize):
        until = time.monotonic() + duration
        while True:
            authorize()
            with self.locked():
                self.check()
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(.035, remaining))

    def travel(self, event, authorize):
        end = event["x"], event["y"]
        start = self.aimed = self.aimed or self.pointer()
        dragging = self.pressed()
        default = min(450, round(math.dist(start, end))) if dragging else 0
        duration = event.get("ms", default) / 1000
        segments = max(1, min(48, math.ceil(duration / .025)))
        began = time.monotonic()
        for index in range(1, segments + 1):
            self.wait_checked(max(0, began + duration*index/segments - time.monotonic()), authorize)
            xy = tuple(round(a + (b-a) * index/segments) for a, b in zip(start, end))
            with self.locked():
                authorize()
                self.check(dragging or index > 1)
                self.visible(xy)
                if self.position is None:
                    self.position = self.aimed = self.pointer()
                way = (xy[0] - self.aimed[0], xy[1] - self.aimed[1]) if self.holds(dragging) else None
                move_to(self.display, self.root, xy, way)
                self.read_transitions()
                self.moved = False          # (that was this gesture's own motion)
                self.position, self.aimed = (self.position[0] + way[0], self.position[1] + way[1]) if way else xy, xy
                if self.receipt["phase"] == "PRE_INPUT":
                    self.receipt.update(phase="POINTER_MOVED", input_dispatched="POINTER_ONLY")
                self.check(True)

    def send(self, kind, code, pressed, authorized, over=False):
        """over: the end of a press that went where it was meant to. What the press has done by now (a dialog came up, a game took the pointer to its
        middle) does not keep it down."""
        with self.locked():
            authorized()
            if not over:
                self.check(kind == "button")
            if kind == "button" and not over:
                self.visible(self.position)
                if pressed:
                    self.holds(self.pressed())          # (asked before the button is down: a move with it down goes by this answer)
            done = self.transition(kind, code, pressed)
        if not done:
            self.witness(kind, code, pressed)

    def tap(self, kind, code, pressed, authorized):
        """A press or a release as a person makes it: what is let go right after it went down was down for a tap, and is up for a moment before it goes
        down again. Where the caller has timed it, or holds it from an earlier call, it goes as the caller says."""
        at, timed, where = self.last.get((kind, code), (0, None, None))
        over = not pressed and timed is not None and (kind == "key" or where == self.position)        # (a button let go elsewhere is a drop)
        while timed == self.timed and (left := at + (APART_S if pressed else PRESS_S) - time.monotonic()) > 0:
            authorized()
            time.sleep(min(.035, left))
        self.send(kind, code, pressed, authorized, over)
        self.last[kind, code] = time.monotonic(), self.timed, self.position

    def execute(self, events, authorize, validate, on_transition):
        started, self.aimed = time.monotonic(), None
        limit = LIMIT_S + (PRESS_S + APART_S) * sum(e["op"].endswith("_down") for e in events)
        def authorized():
            authorize()
            if time.monotonic() - started > limit:
                raise Changed("The input interval expired. Inspect the current application.")
        if self.follows:                    # from where the pointer is by now
            with self.locked():
                self.check()
        for index, event in enumerate(events):
            authorized()
            validate(event, index)
            op = event["op"]
            self.timed += "ms" in event
            if op == "wait":
                self.wait_checked(event["ms"]/1000, authorized)
            elif op == "move":
                self.travel(event, authorized)
            elif op == "wheel":
                code = WHEELS[event["direction"]]
                for tick in range(event["amount"]):
                    if tick:
                        self.wait_checked(.055, authorized)
                    self.send("button", code, True, authorized)
                    self.send("button", code, False, authorized)
            else:
                kind, direction = op.split("_")
                self.tap(kind, self.codes[event["key"]] if kind == "key" else BUTTONS[event["button"]], direction == "down", authorized)
            self.receipt["events_completed"] = index + 1
            on_transition(event, index)
        self.receipt["elapsed_ms"] = round((time.monotonic() - started) * 1000)

    def cut_short(self, left):
        """What is still down and was to stay down longer, by the events that were left to do: a wait comes before its end, or its end is not among them."""
        early = dict.fromkeys(self.held)
        for event in left:
            if event["op"] == "wait":
                break
            if event["op"].endswith("_up"):
                kind = event["op"][:-3]
                early.pop((kind, self.codes.get(event["key"]) if kind == "key" else BUTTONS[event["button"]]), None)
        return list(early)

    def cleanup(self):
        """Release in reverse order under one private-server grab; preserve replacement presses."""
        if not self.held:
            return
        late = []
        with self.locked():
            self.read_transitions()
            for kind, code in reversed(list(self.held)):
                try:
                    xtest.fake_input(self.display, NATIVE[kind, False], code)
                    if self.read_transitions((kind, code, False)):
                        self.receipt["cleanup_releases"] += 1
                    else:
                        late.append((kind, code, False))
                finally:
                    self.held.pop((kind, code), None)
        # A window manager that has not let the press go on yet keeps the release back as well (`witness`).
        until = time.monotonic() + WM_S
        while late and time.monotonic() < until:
            time.sleep(.002)
            with self.locked():
                if self.read_transitions(late[0]):
                    self.receipt["cleanup_releases"] += 1
                    late.pop(0)
        if late:
            self.receipt.update(phase="UNKNOWN", input_dispatched="UNKNOWN")
            raise Changed("The cleanup release could not be confirmed.")
