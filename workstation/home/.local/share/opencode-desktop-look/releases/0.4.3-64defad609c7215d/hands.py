"""Acting on an X11 screen as a person would: pointer, buttons, keys; noticing the person's own input at once; the sign that says what is going on.
Everything that is pressed here is released here, also when it is stopped in the middle."""
import collections
import contextlib
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw
from Xlib import XK, X, error
from Xlib.ext import screensaver, shape, xinput, xtest

from look import frame
from pictures import MARK, font
from screen import OWN, Refused, Screen

BUTTONS = {'left': 1, 'middle': 2, 'right': 3}
WAIT = 10                   # seconds that another agent's step is waited for
NAMES = {'enter': 'Return', 'return': 'Return', 'esc': 'Escape', 'escape': 'Escape', 'del': 'Delete', 'delete': 'Delete', 'ins': 'Insert', 'insert': 'Insert', 'backspace': 'BackSpace', 'bksp': 'BackSpace', 'tab': 'Tab', 'space': 'space', 'spacebar': 'space',
         'pgup': 'Page_Up', 'pageup': 'Page_Up', 'page_up': 'Page_Up', 'pgdn': 'Page_Down', 'pgdown': 'Page_Down', 'pagedown': 'Page_Down', 'page_down': 'Page_Down', 'home': 'Home', 'end': 'End', 'up': 'Up', 'down': 'Down', 'left': 'Left', 'right': 'Right',
         'menu': 'Menu', 'plus': 'plus', '+': 'plus', 'minus': 'minus', '-': 'minus', 'comma': 'comma', ',': 'comma', '.': 'period', 'period': 'period', '/': 'slash', 'slash': 'slash', ';': 'semicolon', '=': 'equal', '[': 'bracketleft', ']': 'bracketright', '`': 'grave', "'": 'apostrophe', '\\': 'backslash'}
MODIFIERS = {'ctrl': 'Control_L', 'control': 'Control_L', 'shift': 'Shift_L', 'alt': 'Alt_L', 'option': 'Alt_L', 'super': 'Super_L', 'win': 'Super_L', 'cmd': 'Super_L', 'meta': 'Super_L'}


class Stopped(Exception):
    """Nothing more is done: the person took the mouse or the keyboard (`user`), the call was cancelled, or what was meant is not what would get it."""

    def __init__(self, why, user=False, code='CHANGED'):
        super().__init__(why)
        self.why, self.user, self.code = why, user, code
        self.at = time.time()           # when it was seen (a card press soon after is the same click)


def asked_for(stopped):
    """A stop the user asked for elsewhere (停止 on the 「整个桌面」 card or the Watch, or one another step saw), not their
    hand on this desktop's mouse or keyboard."""
    from act import CARD_STOP_WHY, ELSEWHERE_WHY
    return stopped.why in (CARD_STOP_WHY, ELSEWHERE_WHY)


class Guard:
    """A process of its own that lets go of what is still pressed when this one ends, however it ends (guard.py)."""

    def __init__(self, name, auth):
        run = [sys.executable, '-I', '-B', str(Path(__file__).resolve().parent / 'guard.py'), name]
        if os.environ.get('OPENCODE_DESKTOP_SCOPE', '1') == '1':
            # Not in this service's own group: what ends that at once would end it, too.
            scope = ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect', f'--unit=opencode-desktop-guard-{os.getpid()}-{time.monotonic_ns()}']
            if self.start([*scope, *run], auth):
                return
        if not self.start(run, auth):
            raise Refused('NO_GUARD', 'It could not be made sure that no key stays pressed when this ends; nothing was done.')

    def start(self, run, auth):
        try:
            self.p = subprocess.Popen(run, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True, env={**os.environ, **({'XAUTHORITY': auth} if auth else {})})
        except OSError:
            return False
        ready, _, _ = select.select([self.p.stdout], [], [], 5)
        if ready and self.p.stdout.readline().strip() == 'ready':
            return True
        self.close()
        return False

    @property
    def alive(self):
        return self.p.poll() is None

    def tell(self, sign, kind, detail):
        try:
            self.p.stdin.write(f"{sign}{'k' if kind in (X.KeyPress, X.KeyRelease) else 'b'} {detail}\n")
            self.p.stdin.flush()
        except (OSError, ValueError) as failure:
            raise Stopped('it could no longer be made sure that no key stays pressed') from failure

    def close(self):
        for end in (self.p.stdin, self.p.stdout):
            try:
                end.close()
            except OSError:
                pass
        try:
            self.p.wait(1)
        except subprocess.TimeoutExpired:
            self.p.kill()


class Watch:
    """Notices the person's own input, on a connection and a thread of its own: by the device it comes from, and through the XTEST devices everything that was
    not announced here (a person on a remote desktop comes that way)."""

    def __init__(self, name, auth):
        self.s = Screen(name, auth)
        d = self.s.d
        if not d.has_extension('XInputExtension'):
            raise Refused('NO_INPUT', 'This screen does not tell who moves the pointer (no XInput); nothing was done.')
        # 2.2: raw events come also while another program holds a grab (a menu that is open).
        xinput.XIQueryVersion(display=d.display, opcode=d.display.get_extension_major(xinput.extname), major_version=2, minor_version=2)
        self.ours, self.sent, self.guarded = set(), {}, threading.Lock()
        self.learn()
        self.s.root.xinput_select_events([(xinput.AllDevices, xinput.HierarchyChangedMask), (xinput.AllMasterDevices, xinput.RawKeyPressMask | xinput.RawButtonPressMask | xinput.RawMotionMask)])
        d.sync()
        self.last, self.what, self.moves, self.alive = time.monotonic() - self.idle(d), '', [], True
        # The user's input as bursts [start, end] (monotonic; a pause over half a second starts a new one): however long
        # the user goes on, the first input after any moment is known.
        self.seen = collections.deque()               # the last 10 minutes of it: longer than any step can run
        self.stop_r, self.stop_w = os.pipe()
        threading.Thread(target=self.run, daemon=True).start()

    def idle(self, d):
        """Seconds without any input, also from before this began to watch."""
        try:
            return self.s.root.screensaver_query_info().idle / 1000
        except (error.XError, AttributeError):
            return 0.0

    def learn(self):
        self.ours = {dev.deviceid for dev in self.s.d.xinput_query_device(xinput.AllDevices).devices if 'XTEST' in (dev.name if isinstance(dev.name, str) else bytes(dev.name).decode('utf-8', 'replace'))}

    def note(self, now):
        if self.seen and now - self.seen[-1][1] <= 0.5:
            self.seen[-1][1] = now
        else:
            self.seen.append([now, now])
        while self.seen and self.seen[0][1] < now - 600:
            self.seen.popleft()

    def first_after(self, since):
        """When the first input after `since` was seen (monotonic): a burst going on across `since` counts from `since`
        (as early as it can have been, never later); the latest when nothing is known (it can only date it later)."""
        for start, end in list(self.seen):
            if end > since:
                return max(start, since)
        return self.last

    @staticmethod
    def wall(t):
        return time.time() - max(0.0, time.monotonic() - t)

    def announce(self, kind):
        """An event of this program follows."""
        with self.guarded:
            self.sent.setdefault(kind, []).append(time.monotonic())

    def announced(self, kind):
        with self.guarded:
            waiting = self.sent.setdefault(kind, [])
            while waiting and time.monotonic() - waiting[0] > 0.7:
                waiting.pop(0)          # it made none (the pointer stood there already)
            return bool(waiting) and waiting.pop(0) is not None

    def run(self):
        d = self.s.d
        try:
            while self.alive:
                if not d.pending_events():
                    ready, _, _ = select.select([d.fileno(), self.stop_r], [], [], 5)
                    if self.stop_r in ready:
                        break
                    continue
                e = d.next_event()
                if getattr(e, 'type', None) != 35:
                    continue
                if e.evtype == xinput.HierarchyChanged:
                    self.learn()
                    continue
                data = e.data if isinstance(e.data, (bytes, bytearray)) else b''
                if len(data) < 14:
                    continue
                # xXIRawEvent after the first ten bytes: deviceid, time, detail, sourceid
                _, _, _, source = struct.unpack_from('=HIIH', data, 0)
                if source in self.ours and self.announced({xinput.RawMotion: X.MotionNotify, xinput.RawButtonPress: X.ButtonPress}.get(e.evtype, X.KeyPress)):
                    continue
                now = time.monotonic()
                if e.evtype == xinput.RawMotion:
                    # A desk that trembles is nobody: three moves within half a second are.
                    self.moves = [t for t in self.moves if now - t < 0.5] + [now]
                    if len(self.moves) >= 3:
                        self.last, self.what = now, 'the mouse'
                        self.note(now)
                else:
                    self.last, self.what = now, 'the keyboard' if e.evtype == xinput.RawKeyPress else 'the mouse'
                    self.note(now)
        except (error.XError, error.ConnectionClosedError, OSError, ValueError):
            pass
        self.alive = False
        self.s.close()
        for end in (self.stop_r, self.stop_w):
            try:
                os.close(end)
            except OSError:
                pass

    def close(self):
        self.alive = False
        try:
            os.write(self.stop_w, b'x')
        except OSError:
            pass


class Lock:
    """One at a time acts on this screen, of all programs of this kind and this user."""

    def __init__(self, name):
        self.name, self.s = f'\0opencode-desktop-act-{os.getuid()}-{name}', None

    def __enter__(self):
        self.s, end = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM), time.monotonic() + WAIT
        while True:
            try:
                self.s.bind(self.name)
                return self
            except OSError as failure:
                if time.monotonic() > end:
                    self.s.close()
                    raise Refused('BUSY', 'Another agent is operating the desktop right now; nothing was done. Try again in a moment.') from failure
                time.sleep(0.2)

    def __exit__(self, *_):
        self.s.close()


class Sign:
    """What the person sees while something is done: a frame around the place, and a line that says what and how to stop it. Clicks go through both. It is
    taken away before every picture."""

    def __init__(self, s, text, box):
        self.s, self.text, self.box, self.windows = s, text, box, []

    def show(self):
        if self.windows or os.environ.get('OPENCODE_DESKTOP_NO_FLASH'):
            return
        try:
            self.windows = frame(self.s, self.box)
            self.windows.append(self.line())
            self.s.d.sync()
        except error.XError:
            pass

    def line(self):
        area = next((m['box'] for m in self.s.monitors() if m['primary']), self.s.size())
        size = max(16, round(area[3] / 90))
        width = int(font(size).getlength(self.text)) + 2 * size
        height, depth = size * 2, self.s.d.screen().root_depth
        image = Image.new('RGB', (width, height), (24, 24, 24))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, width - 1, height - 1], outline=MARK, width=max(2, size // 8))
        draw.text((width / 2, height / 2), self.text, fill=(240, 240, 240), font=font(size), anchor='mm')
        w = self.s.root.create_window(area[0] + (area[2] - width) // 2, area[1] + max(40, area[3] // 40), width, height, 0, X.CopyFromParent, X.InputOutput, X.CopyFromParent, background_pixel=0, override_redirect=True, event_mask=0)
        w.set_wm_class(OWN, OWN)
        w.shape_rectangles(shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])
        w.map()
        data = image.convert('RGBX').tobytes('raw', 'BGRX')
        gc = w.create_gc()
        # The picture is the window's ground, so that whatever uncovers it draws it again.
        pixmap = w.create_pixmap(width, height, depth)
        for y in range(0, height, 16):
            high = min(16, height - y)
            pixmap.put_image(gc, 0, y, width, high, X.ZPixmap, depth, 0, data[y * width * 4:(y + high) * width * 4])
        w.change_attributes(background_pixmap=pixmap)
        w.clear_area(0, 0, 0, 0, False)
        pixmap.free()
        gc.free()
        return w

    def hide(self):
        for w in self.windows:
            try:
                w.destroy()
            except error.XError:
                pass
        if self.windows:
            self.s.d.sync()
            time.sleep(0.06)        # until the compositor has drawn what was behind
        self.windows = []


class Hands:
    """The pointer, the buttons and the keys of one step. `since`: from when on the person must not have touched anything. `sure` is asked right before every
    press of a button or a key: (code, why) when it must not be done, or None."""

    def __init__(self, s, watch, cancelled, since=None, guard=None, seconds=45):
        self.s, self.watch, self.cancelled, self.guard, self.sure = s, watch, cancelled, guard, None
        self.before_key = None  # (keycode, keycodes held) -> (code, why) or None: checked before each key goes (act: a terminal that came up)
        self.card = None        # 停止 pressed on the side panel's desktop card (act.card_stop), checked with the rest
        self.gate = contextlib.nullcontext      # around sending each input but a let-go (act: the consent's own lock)
        self.down, self.at, self.since, self.end, self.did = [], None, time.monotonic() if since is None else since, time.monotonic() + seconds, []

    def by_input(self):
        """The user's own input, dated when the watcher saw the first of it since this step's start (wall clock, as the
        card's presses are): later input, a click on 停止 among it, never moves that date."""
        stopped = Stopped(f'the user used {self.watch.what or "the mouse or the keyboard"}', user=True)
        stopped.at = self.watch.wall(self.watch.first_after(self.since))
        return stopped

    def user_check(self, card=True):
        """Everything but cancellation and the time limit (a cancelled step still takes back what it holds): the user's
        input or 停止 on the card (their stop), a watcher no longer there (fail closed), the pointer moved by anyone else.
        `card` False: the user's own hand only (a stop asked for is being carried out already)."""
        if card and self.card and self.card():
            from act import CARD_STOP_WHY
            raise Stopped(CARD_STOP_WHY, user=True)
        if not self.watch.alive:
            raise Stopped('it can no longer be seen whether the user is using the mouse or the keyboard')
        if self.watch.last > self.since:
            raise self.by_input()
        if self.at is not None:
            x, y, _, _ = self.s.pointer()
            if abs(x - self.at[0]) > 3 or abs(y - self.at[1]) > 3:
                raise Stopped('the pointer was moved by something else', user=True)

    def check(self):
        """The person has input of their own, the call was cancelled, or it takes too long: no further event."""
        if self.cancelled():
            raise Stopped('cancelled')
        if self.card and self.card():
            from act import CARD_STOP_WHY
            raise Stopped(CARD_STOP_WHY, user=True)
        if not self.watch.alive:
            raise Stopped('it can no longer be seen whether the user is using the mouse or the keyboard')
        if self.watch.last > self.since:
            raise self.by_input()
        if self.at is not None:
            x, y, _, _ = self.s.pointer()
            if abs(x - self.at[0]) > 3 or abs(y - self.at[1]) > 3:
                raise Stopped('the pointer was moved by something else', user=True)
        if time.monotonic() > self.end:
            raise Stopped('it takes too long for one step')

    def event(self, kind, detail=0, x=0, y=0):
        if kind in (X.ButtonPress, X.KeyPress):
            self.check()
            why = self.sure() if self.sure else None
            if not why and kind == X.KeyPress and self.before_key:
                why = self.before_key(detail, {code for _, code in self.down})
            if why:
                raise Stopped(why[1], code=why[0])
            if self.guard:
                self.guard.tell('+', kind, detail)
            self.down.append((X.ButtonRelease if kind == X.ButtonPress else X.KeyRelease, detail))
        if kind in (X.MotionNotify, X.ButtonPress, X.KeyPress):
            with self.gate():
                self.watch.announce(kind)
                xtest.fake_input(self.s.d, kind, detail, x=x, y=y)
                self.s.d.sync()
        else:
            xtest.fake_input(self.s.d, kind, detail, x=x, y=y)
            self.s.d.sync()
        if kind in (X.ButtonRelease, X.KeyRelease):
            if (kind, detail) in self.down:
                self.down.remove((kind, detail))
            if self.guard:
                self.guard.tell('-', kind, detail)

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.check()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.03, left))

    def move(self, x, y, steps=4):
        self.check()
        x0, y0, _, _ = self.s.pointer()
        for n in range(1, steps + 1):
            self.at = (round(x0 + (x - x0) * n / steps), round(y0 + (y - y0) * n / steps))
            self.event(X.MotionNotify, 0, *self.at)
            time.sleep(0.008)
        self.pause(0.05)

    def hold(self, names):
        """Modifiers held from here on (a click with ctrl), until they are let go."""
        names = '+'.join(map(str, names)) if isinstance(names, (list, tuple)) else str(names or '')
        for part in names.replace('+', ' ').replace(',', ' ').split():
            name = MODIFIERS.get(part.lower())
            if name is None or name == 'Super_L':
                raise Refused('INVALID', 'hold is ctrl, shift or alt, or several of them.')
            self.event(X.KeyPress, self.code(XK.string_to_keysym(name))[0])

    def click(self, button=1, times=1):
        for n in range(times):
            if n:
                self.pause(0.06)
            self.event(X.ButtonPress, button)
            landed = self.landed()
            self.pause(0.04)
            self.event(X.ButtonRelease, button)
            self.did.append((f'{"double-" if n else ""}clicked at [{self.at[0]}, {self.at[1]}]' if self.at else 'clicked') + landed)

    def landed(self):
        """Where the pointer really was when the button went down, read back from the X server (2026-12-06): the
        click's own receipt, not the aim. Empty when it cannot be read."""
        if self.at is None:
            return ''
        try:
            x, y, _, _ = self.s.pointer()
        except Exception:
            return ''
        off = ((x - self.at[0]) ** 2 + (y - self.at[1]) ** 2) ** 0.5
        return f' (pointer read back at [{x}, {y}], {off:.1f} px from the aim)'

    def scroll(self, down):
        self.did.append('scrolled nothing yet')
        for n in range(abs(down)):
            self.event(X.ButtonPress, 5 if down > 0 else 4)
            self.event(X.ButtonRelease, 5 if down > 0 else 4)
            self.did[-1] = f'scrolled {n + 1} of {abs(down)} notches'
            self.pause(0.03)

    def drag(self, to, arrived, button=1):
        """From where the pointer is; `arrived` tells (code, why) when it must not be dropped there. What is stopped is put back where it was taken."""
        x0, y0 = self.at
        self.event(X.ButtonPress, button)
        try:
            self.pause(0.12)
            steps = max(8, int(max(abs(to[0] - x0), abs(to[1] - y0)) / 24))
            for n in range(1, steps + 1):
                self.check()
                self.at = (round(x0 + (to[0] - x0) * n / steps), round(y0 + (to[1] - y0) * n / steps))
                self.event(X.MotionNotify, 0, *self.at)
                time.sleep(0.012)
            self.pause(0.15)
            why = arrived()
            if why:
                raise Stopped(why[1], code=why[0])
        except Stopped as stopped:
            if asked_for(stopped):
                # 停止 on the card or the Watch, or a stop another step saw: the user's hand is not on the mouse, so what is
                # dragged must not be dropped wherever the drag happened to be. It is cancelled and taken back.
                self.cancel_drag(x0, y0)
                raise stopped
            if stopped.user:
                # The user took over: nothing more moves (the hand is theirs now); the button is let go where it is.
                self.did.append('let go of it where it was (the user took over)')
                raise stopped
            try:
                # Before anything moves (and before the pointer's place is taken as the start): the user first, checked
                # against where the drag last put the pointer.
                self.user_check()
                # From where the drag itself put the pointer (just checked to be there): never a fresh reading, which
                # would take a move of the user's as the start.
                if self.at is None:
                    self.at = (x0, y0)
                x, y = self.at
                for n in range(1, 5):           # as a hand would: what follows the pointer comes back with it
                    self.user_check()           # the user (their input, 停止 on the card) comes first, also here
                    with self.gate():           # on the yes, like every motion: after a stop the button is only let go
                        self.at = (round(x + (x0 - x) * n / 4), round(y + (y0 - y) * n / 4))
                        self.watch.announce(X.MotionNotify)
                        xtest.fake_input(self.s.d, X.MotionNotify, 0, x=self.at[0], y=self.at[1])
                        self.s.d.sync()
                    time.sleep(0.04)
                for _ in range(4):              # the last moment before letting go is watched too
                    self.user_check()
                    time.sleep(0.03)
                self.user_check()
                self.did.append('let go of it where it was taken')
            except Stopped as then:
                if asked_for(then):
                    self.cancel_drag(x0, y0)
                    raise then from None
                if then.user:
                    # The user took over while it was being taken back: let go where it is, and it is their stop.
                    self.did.append('let go of it where it was (the user took over)')
                    raise then from None
                self.did.append('let go of it where it was (stopped before it could be taken back)')
            raise stopped
        self.event(X.ButtonRelease, button)
        self.did.append(f'dragged from [{x0}, {y0}] to [{to[0]}, {to[1]}]')

    def cancel_drag(self, x0, y0):
        """A drag stopped by a stop that was asked for, not by the user's hand: Escape while the button is still held
        (toolkits that drag files or text cancel the drop), then back to where it was taken, so that letting go there
        drops nothing anywhere else. Not through the consent gate (that yes is gone, and this only undoes), but the user's
        own hand comes first all through: their input, or a pointer someone else moved, and it is let go where it is."""
        try:
            self.user_check(card=False)
            escape = self.code(XK.XK_Escape)
            if escape:
                if self.guard:
                    self.guard.tell('+', X.KeyPress, escape[0])
                self.watch.announce(X.KeyPress)
                xtest.fake_input(self.s.d, X.KeyPress, escape[0])
                self.s.d.sync()
                time.sleep(0.03)
                xtest.fake_input(self.s.d, X.KeyRelease, escape[0])
                self.s.d.sync()
                if self.guard:
                    self.guard.tell('-', X.KeyRelease, escape[0])
            x, y = self.at or (x0, y0)
            for n in range(1, 5):
                self.user_check(card=False)
                self.at = (round(x + (x0 - x) * n / 4), round(y + (y0 - y) * n / 4))
                self.watch.announce(X.MotionNotify)
                xtest.fake_input(self.s.d, X.MotionNotify, 0, x=self.at[0], y=self.at[1])
                self.s.d.sync()
                time.sleep(0.04)
            for _ in range(4):                  # the last moment before letting go is watched too
                self.user_check(card=False)
                time.sleep(0.03)
            self.did.append('cancelled it (Escape) and let go of it where it was taken')
        except Stopped as then:
            self.did.append('let go of it where it was (the user took over)' if then.user else 'let go of it where it was (stopped before it could be taken back)')
        except (error.XError, error.ConnectionClosedError, OSError):
            self.did.append('let go of it where it was (the desktop did not answer)')

    # -------------------------------------------------------- keys
    def code(self, keysym):
        """(keycode, needs shift) of a key on this keyboard, or None."""
        for code, index in sorted(self.s.d.keysym_to_keycodes(keysym), key=lambda c: c[1]):
            if index in (0, 1):
                return code, index == 1
        return None

    def combination(self, text):
        """[(name, keycode)] of "ctrl+shift+s", the modifiers first; and its plain names."""
        whole = ''.join(text.split())
        parts = [p for p in whole[:-1].split('+') if p] + ['plus'] if whole.endswith('+') else whole.split('+')
        if not whole or '' in parts:
            raise Refused('INVALID', 'key is a key or a combination, like "Return", "ctrl+s", "alt+Left".')
        keys, names = [], []
        for n, part in enumerate(parts):
            low = part.lower()
            if n < len(parts) - 1 or (len(parts) == 1 and low in MODIFIERS):
                if low not in MODIFIERS:
                    raise Refused('INVALID', f'“{part}” is no modifier; a key is like "ctrl+s", "Return", "alt+Left".')
                name = MODIFIERS[low]
            else:
                name = NAMES.get(low) or (low.upper() if low[:1] == 'f' and low[1:].isdigit() else part if len(part) > 1 else part.lower() if part.isalpha() and len(parts) > 1 else part)
            keysym = XK.string_to_keysym(name)
            if not keysym and len(name) == 1:
                keysym = ord(name) if ord(name) < 256 else 0x01000000 | ord(name)
            found = self.code(keysym) if keysym else None
            if not found:
                raise Refused('INVALID', f'“{part}” is no key of this keyboard.')
            if found[1] and not any(k == 'Shift_L' for k, _ in keys):
                keys.append(('Shift_L', self.code(XK.XK_Shift_L)[0]))
            keys.append((name, found[0]))
            names.append(name.lower().replace('_l', ''))
        return keys, names

    def chord(self, keys, calm=0.03):
        for _, code in keys:
            self.event(X.KeyPress, code)
            time.sleep(calm / 3)
        if calm:
            self.pause(calm)
        for _, code in reversed(keys):
            self.event(X.KeyRelease, code)
        if calm:
            self.pause(calm)

    def hold_keys(self, keys, seconds, still=lambda: None):
        """Pressed together, held exactly that long, then released. Stopped at once (everything held let go of by let_go)
        when the user moves, it is cancelled, or still() raises (the keyboard went to another window)."""
        for _, code in keys:
            self.event(X.KeyPress, code)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            still()
            self.pause(min(0.03, max(0.0, end - time.monotonic())))
        still()
        for _, code in reversed(keys):
            self.event(X.KeyRelease, code)
        self.pause(0.03)

    def plan(self, text):
        """The keys of plain characters; None when this keyboard has not all of them: a new line or a tab would press Return or Tab, which sends a message or
        leaves the field."""
        plan, caps = [], bool(self.s.pointer()[3] & X.LockMask)
        for c in text:
            found = None if c in '\n\t' else self.code(ord(c) if ord(c) < 256 else 0x01000000 | ord(c))
            if not found:
                return None
            plan.append((found[0], found[1] != (caps and c.isalpha())))
        return plan

    def spell(self, plan):
        shift = self.code(XK.XK_Shift_L)[0]
        self.did.append('typed nothing yet')
        for n, (code, shifted) in enumerate(plan, 1):
            self.chord(([('Shift_L', shift)] if shifted else []) + [('', code)], 0)
            self.did[-1] = f'typed {n} of {len(plan)} characters'
            time.sleep(0.006)

    def let_go(self):
        """Whatever is still held is released, whatever happened."""
        for kind, detail in reversed(list(self.down)):
            try:
                self.event(kind, detail)
            except (error.XError, error.ConnectionClosedError, OSError, Stopped):
                pass
        self.down = []
