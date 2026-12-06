"""A virtual game controller for the agent (an Xbox 360 pad through /dev/uinput): games that want a pad get one, as if the
user had plugged it in for one step: made, used, removed (no controller is left behind between steps). Every input ends
neutral: whatever was pressed or pushed is let go of, also when a step is stopped half-way.
Limit: like a real controller, while it exists every program that reads controllers sees it, not only the window in
front; the agent only works it while the allowed window has the keyboard, and only for the length of a step."""
import contextlib
import fcntl
import os
import struct
import threading
import time

# linux/input-event-codes.h, linux/uinput.h
EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ, ABS_HAT0X, ABS_HAT0Y = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x10, 0x11
BUTTONS = {'a': 0x130, 'b': 0x131, 'x': 0x133, 'y': 0x134, 'lb': 0x136, 'rb': 0x137, 'back': 0x13a, 'select': 0x13a, 'start': 0x13b,
           'guide': 0x13c, 'home': 0x13c, 'ls': 0x13d, 'rs': 0x13e}
DPAD = {'up': (ABS_HAT0Y, -1), 'down': (ABS_HAT0Y, 1), 'left': (ABS_HAT0X, -1), 'right': (ABS_HAT0X, 1)}
STICKS = {'lstick': (ABS_X, ABS_Y), 'rstick': (ABS_RX, ABS_RY)}
TRIGGERS = {'lt': ABS_Z, 'rt': ABS_RZ}
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT = 0x40045564, 0x40045565, 0x40045567
UI_DEV_SETUP, UI_ABS_SETUP, UI_DEV_CREATE, UI_DEV_DESTROY = 0x405c5503, 0x401c5504, 0x5501, 0x5502
BUS_USB = 0x03


class PadError(Exception):
    pass


class Pad:
    def __init__(self, path='/dev/uinput'):
        self.path, self.fd, self.lock = path, None, threading.Lock()

    def _open(self):
        if self.fd is not None:
            return
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as failure:
            raise PadError(f'no virtual controller can be made here ({failure.strerror})') from None
        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
            for code in set(BUTTONS.values()):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            for axis, lo, hi in ((ABS_X, -32768, 32767), (ABS_Y, -32768, 32767), (ABS_RX, -32768, 32767), (ABS_RY, -32768, 32767),
                                 (ABS_Z, 0, 255), (ABS_RZ, 0, 255), (ABS_HAT0X, -1, 1), (ABS_HAT0Y, -1, 1)):
                fcntl.ioctl(fd, UI_SET_ABSBIT, axis)
                # struct uinput_abs_setup { __u16 code; struct input_absinfo { value, minimum, maximum, fuzz, flat, resolution } }
                fcntl.ioctl(fd, UI_ABS_SETUP, struct.pack('HxxiiiiII', axis, 0, lo, hi, 16 if hi > 1 else 0, 128 if hi > 255 else 0, 0)[:28])
            # struct uinput_setup { struct input_id { bustype, vendor, product, version }; char name[80]; __u32 ff_effects_max }
            name = b'Microsoft X-Box 360 pad (OpenCode agent)'
            fcntl.ioctl(fd, UI_DEV_SETUP, struct.pack('HHHH80sI', BUS_USB, 0x045e, 0x028e, 0x0114, name, 0))
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except OSError as failure:
            os.close(fd)
            raise PadError(f'the virtual controller could not be made ({failure.strerror})') from None
        self.fd = fd

    def _emit(self, kind, code, value):
        now = time.time()
        sec, usec = int(now), int((now % 1) * 1e6)
        os.write(self.fd, struct.pack('llHHi', sec, usec, kind, code, value))

    def _sync(self):
        self._emit(EV_SYN, SYN_REPORT, 0)

    def neutral(self):
        """Everything let go of: buttons up, sticks centred, triggers released, d-pad centred."""
        if self.fd is None:
            return
        for code in set(BUTTONS.values()):
            self._emit(EV_KEY, code, 0)
        for axis in (ABS_X, ABS_Y, ABS_RX, ABS_RY, ABS_Z, ABS_RZ, ABS_HAT0X, ABS_HAT0Y):
            self._emit(EV_ABS, axis, 0)
        self._sync()

    def press(self, inputs, hold_s, still, gate=contextlib.nullcontext):
        """inputs: names ("a", "start", "up") and settings ("lstick:0.0,-1.0" a stick, "rt:1.0" a trigger), all at once; held
        hold_s seconds (at least a frame of a game), then let go of. still() raises when the step must stop (the user
        moved, it was cancelled, the allowed window is no longer in front): called right before anything is sent and
        every 20 ms while held. The device exists only for this step: made, used, removed."""
        with self.lock:
            still()                     # right before the device appears, too
            self._open()
            try:
                # Games and Steam see a new controller only after it has settled (~0.4 s): watched all the while too.
                settled = time.monotonic() + 0.4
                while time.monotonic() < settled:
                    still()
                    time.sleep(0.02)
                still()
                with gate():                # the press itself under the consent (a stop is before it or after it)
                    for item in inputs:
                        self._set(item, True)
                    self._sync()
                end = time.monotonic() + max(0.08, hold_s)
                while time.monotonic() < end:
                    still()
                    time.sleep(min(0.02, max(0.0, end - time.monotonic())))
            finally:
                self.close_locked()

    def _set(self, item, on):
        name, _, value = item.lower().partition(':')
        if name in BUTTONS:
            self._emit(EV_KEY, BUTTONS[name], 1 if on else 0)
        elif name in DPAD:
            axis, way = DPAD[name]
            self._emit(EV_ABS, axis, way if on else 0)
        elif name in STICKS:
            try:
                x, y = (max(-1.0, min(1.0, float(v))) for v in value.split(','))
            except ValueError:
                raise PadError(f'{item}: a stick takes "lstick:x,y" with x and y from -1 to 1 (up is y -1)') from None
            ax, ay = STICKS[name]
            self._emit(EV_ABS, ax, round(x * 32767))
            self._emit(EV_ABS, ay, round(y * 32767))
        elif name in TRIGGERS:
            try:
                v = max(0.0, min(1.0, float(value or 1)))
            except ValueError:
                raise PadError(f'{item}: a trigger takes "rt:0.0..1.0"') from None
            self._emit(EV_ABS, TRIGGERS[name], round(v * 255))
        else:
            raise PadError(f'{item}: not a control of the pad (a b x y lb rb lt rt start back guide ls rs up down left right, lstick:x,y, rstick:x,y)')

    @staticmethod
    def check(inputs):
        """The names are known (before anything is made or pressed)."""
        if not inputs or len(inputs) > 8:
            raise PadError('pad takes 1 to 8 controls at once')
        for item in inputs:
            name, _, value = item.lower().partition(':')
            if name not in BUTTONS and name not in DPAD and name not in STICKS and name not in TRIGGERS:
                raise PadError(f'{item}: not a control of the pad (a b x y lb rb lt rt start back guide ls rs up down left right, lstick:x,y, rstick:x,y)')
            try:
                if name in STICKS:
                    x, y = (float(v) for v in value.split(','))
                elif name in TRIGGERS and value:
                    float(value)
                elif value:
                    raise ValueError
            except ValueError:
                raise PadError(f'{item}: a stick takes "lstick:x,y" (x and y from -1 to 1, up is y -1), a trigger "rt:0.0..1.0", a button no value') from None

    def close_locked(self):
        """Neutral, then removed; removed even when sending neutral fails (no device and no pressed control is left)."""
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        try:
            self.fd = fd
            self.neutral()
        except OSError:
            pass
        finally:
            self.fd = None
            try:
                fcntl.ioctl(fd, UI_DEV_DESTROY)
            except OSError:
                pass
            os.close(fd)

    def close(self):
        with self.lock:
            self.close_locked()
