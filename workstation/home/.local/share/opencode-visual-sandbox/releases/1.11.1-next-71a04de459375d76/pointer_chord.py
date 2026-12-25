"""Bind a finite modifier chord to one pointer gesture on the private X display."""
from Xlib import X, XK
from Xlib.ext import xinput, xtest

from pointer_gesture import Changed, PrivatePointer, RawTransitions


SYMBOLS = {"ctrl": "Control", "shift": "Shift", "alt": "Alt", "super": "Super"}
KEY_EVENTS = (xinput.RawKeyPress, xinput.RawKeyRelease)
BUTTON_EVENTS = (xinput.RawButtonPress, xinput.RawButtonRelease)


def validate(names):
    if (not isinstance(names, list) or not 1 <= len(names) <= len(SYMBOLS)
            or any(type(name) is not str or name not in SYMBOLS for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("modifiers must contain distinct names from ctrl, shift, alt, super")
    return tuple(names)


class ChordTransitions:
    """Share a single XI2 event stream and X server grab with the pointer owner."""
    def __init__(self, connection, names, report):
        self.display = connection
        self.raw = RawTransitions(connection, BUTTON_EVENTS + KEY_EVENTS)
        self.names = names
        self.report = report
        self.left = {name: self.code(symbol + "_L") for name, symbol in SYMBOLS.items()}
        self.owned = {}
        self.expected = None
        self.interrupted = False
        self.started = False
        if not all(self.left[n] for n in names):
            raise Changed("A requested modifier is missing from this private keymap.")

    def code(self, symbol):
        return self.display.keysym_to_keycode(XK.string_to_keysym(symbol))

    @staticmethod
    def down(keymap, code):
        return bool(code and keymap[code // 8] & (1 << (code % 8)))

    def drain(self):
        buttons = []
        for code, kind in self.raw.drain():
            if kind in BUTTON_EVENTS:
                buttons.append((code, kind))
            elif self.expected == (code, kind):
                self.expected = None
            else:
                self.interrupted = True
                name = self.owned.pop(code, None)
                if name is not None:
                    self.report["externally_changed"].append(name)
        return buttons

    def emit(self, code, pressed):
        self.expected = (code, KEY_EVENTS[0 if pressed else 1])
        xtest.fake_input(self.display, X.KeyPress if pressed else X.KeyRelease, code)
        self.drain()
        if self.expected is not None:
            self.expected = None
            raise Changed("A modifier transition could not be independently verified.")

    def verify(self):
        if self.interrupted:
            raise Changed("Another keyboard input interrupted this pointer gesture.")
        state = self.display.query_keymap()
        held = {8 * pos + bit for pos, mask in enumerate(state) if mask for bit in range(8) if mask & (1 << bit)}
        if held != set(self.owned):
            raise Changed("Keyboard keys are already held or have changed ownership.")
        if not self.started and self.display.screen().root.query_pointer().mask & (
                X.ControlMask | X.ShiftMask | X.Mod1Mask | X.Mod4Mask):
            raise Changed("The private display already has an active keyboard modifier.")

    def hold(self):
        self.verify()
        if self.started:
            return
        self.started = True
        for name in self.names:
            code = self.left[name]
            self.owned[code] = name
            self.emit(code, True)
            self.report["pressed"].append(name)
        self.verify()

    def release(self):
        self.drain()
        failure = None
        for code, name in reversed(list(self.owned.items())):
            try:
                if not self.down(self.display.query_keymap(), code):
                    self.report["externally_changed"].append(name)
                    continue
                self.emit(code, False)
                if self.down(self.display.query_keymap(), code):
                    raise Changed("The modifier release could not be confirmed.")
                self.report["released"].append(name)
            except Exception as exc:
                failure = exc
            finally:
                self.owned.pop(code, None)
        if failure is not None:
            raise Changed("Modifier release is uncertain. Inspect the private display.") from failure


class ModifiedPointer(PrivatePointer):
    def __init__(self, number, button, names, report):
        super().__init__(number, button)
        self.names, self.report = names, report
        self.keys = None

    def initialize(self):
        super().initialize()
        self.keys = ChordTransitions(self.display, self.names, self.report)
        self.raw = self.keys

    def check(self):
        super().check()
        self.keys.verify()

    def press(self):
        self.check()
        self.visible(self.position)
        self.receipt.update(phase="UNKNOWN", input_dispatched="UNKNOWN")
        self.keys.hold()
        super().press()

    def button_up(self):
        return super().release()

    def release(self):
        try:
            return self.button_up()
        finally:
            if self.keys is not None:
                self.keys.release()
