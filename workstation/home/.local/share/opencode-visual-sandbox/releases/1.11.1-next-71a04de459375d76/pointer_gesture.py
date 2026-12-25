"""One short-lived pointer gesture, owned by a call on its private X display."""
from contextlib import contextmanager
import math
import time

from Xlib import X, Xatom, display, error
from Xlib.ext import xinput, xtest
from Xlib.protocol import rq


class Changed(Exception):
    pass


class Elsewhere(Changed):
    """No other hand did it: another window has the keyboard, this one moved, or a program put the pointer elsewhere. A press may have been meant to do that."""


def trajectory(start, via, end):
    """Interpolate by distance and include every named corner exactly."""
    points = [start, *via, end]
    lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
    total = sum(lengths)
    schedule = []
    covered = 0
    for a, b, length in zip(points, points[1:], lengths):
        if not length:
            continue
        segments = max(1, round(16 * length / total))
        for k in range(1, segments + 1):
            fraction = k / segments
            position = tuple(round(x + (y-x)*fraction) for x, y in zip(a, b))
            schedule.append(((covered + length*fraction)/total, position))
        covered += length
    return schedule


def program_holds(connection):
    """Whether a program holds the pointer (a game steered with the mouse, an open menu). Asked for a window that is never shown: the server says
    "already grabbed" before it looks at the window, so nothing is grabbed and no program hears of it. (The pointer is to stay in that window: a
    request that names none lets it out of the window its holder keeps it in, refused or not.)"""
    if not hasattr(connection, "never_shown"):
        connection.never_shown = connection.screen().root.create_window(0, 0, 1, 1, 0, 0, X.InputOnly)
    window = connection.never_shown
    return window.grab_pointer(False, 0, X.GrabModeAsync, X.GrabModeAsync, window, X.NONE, X.CurrentTime) == X.AlreadyGrabbed


def taken_on(box):
    """program_holds, for whoever has no connection to that display."""
    try:
        connection = display.Display(f":{int(box.display)}")
        try:
            return program_holds(connection)
        finally:
            connection.close()
    except Exception:  # noqa: BLE001
        return False


def move_to(connection, root, point, way=None):
    """The pointer goes to this point, or by the `way` to it where a program holds the pointer: a game steered with the mouse reads the motion itself, and
    the X server hands it an absolute one of XTEST as a way of that many pixels. Every move to (641, 420) tilted neverball's floor by 641 and 420 once
    more, and the ball always ran into the same corner (2026-12-23). Nobody else gets a way: while a window manager looks at a click first, the
    pointer is still told where it was, and the next way from there goes too far."""
    if way is None:
        xtest.fake_input(connection, X.MotionNotify, root=root, x=point[0], y=point[1])
    elif any(way):
        connection.warp_pointer(0, 0)       # (a program that took the pointer into its window moved only what is shown: the mouse counted on from where it was)
        xtest.fake_input(connection, X.MotionNotify, detail=1, x=way[0], y=way[1])


# How long a tap of a key or a button is, and how long the same one is up between two: a person's. A program that looks once a frame (a game) saw 5 of 16 keys
# that were down for 12 ms and none of 8 clicks; where the length of a press counts, one in seven of 35 ms made a jump half as high (2026-12-23).
PRESS_S, APART_S = 0.1, 0.05
WM_S = 0.5      # a window manager that sees every click first has answered by then, on a busy machine as well


class RawTransitions:
    """Read only the chosen XI2 event kinds on a dedicated private-display connection."""
    def __init__(self, connection, kinds, include_flags=False):
        self.display = connection
        self.kinds = frozenset(kinds)
        self.include_flags = include_flags
        ext = connection.query_extension('XInputExtension')
        if not ext:
            raise Changed('The private display cannot identify native input transitions.')
        self.opcode = ext.major_opcode
        version = xinput.XIQueryVersion(display=connection.display, opcode=self.opcode, major_version=2, minor_version=2)
        if (version.major_version, version.minor_version) < (2, 1):
            raise Changed('XInput 2.1 is required to observe transitions during a native grab.')
        header = rq.Struct(rq.Card16('deviceid'), rq.Card32('time'), rq.Card32('detail'),
                           rq.Card16('sourceid'), rq.Card16('valuators_len'), rq.Card32('flags'))
        for kind in self.kinds:
            connection.ge_add_event_data(self.opcode, kind, header)
        mask = sum(1 << k for k in self.kinds)
        connection.screen().root.xinput_select_events([(xinput.AllMasterDevices, mask)])
        connection.sync()

    def drain(self):
        self.display.sync()
        observed = []
        while self.display.pending_events():
            event = self.display.next_event()
            if getattr(event, 'extension', None) == self.opcode and event.evtype in self.kinds:
                row = (event.data.detail, event.evtype)
                observed.append((*row, event.data.flags) if self.include_flags else row)
        return observed


class PrivatePointer:
    before_press = None

    def __init__(self, number, button):
        self.display = display.Display(f':{number}')
        self.button = button
        self.mask = (X.Button1Mask, X.Button2Mask, X.Button3Mask, X.Button4Mask, X.Button5Mask)
        self.root = self.display.screen().root
        self.owned = False
        self.position = None
        self.taken = False                      # a program holds the pointer (holds)
        self.pre_press_windows = frozenset()
        self.drag_feedback_window = None
        self.receipt = {'phase': 'PRE_INPUT', 'input_dispatched': False, 'replay_safe': False}

    @contextmanager
    def locked(self):
        self.display.grab_server()
        try:
            yield
        finally:
            self.display.ungrab_server()
            self.display.sync()

    def observe_buttons(self):
        d = self.display
        if not d.has_extension('XTEST'):
            raise Changed('The private display cannot verify native pointer ownership.')
        self.raw = RawTransitions(d, (xinput.RawButtonPress, xinput.RawButtonRelease))
        self.owner = self.focus()

    def initialize(self):
        self.observe_buttons()
        d = self.display
        if not self.owner[0] or not self.owner[1]:
            raise Changed('The private display has no focused client.')
        self.client = d.create_resource_object('window', self.owner[0])
        focus = d.create_resource_object('window', self.owner[1])
        for _ in range(32):
            if focus == self.client:
                break
            if focus == self.root:
                raise Changed('Keyboard focus is outside the active client.')
            focus = focus.query_tree().parent
        else:
            raise Changed('Keyboard focus could not be bound to the active client.')
        self.frame = self.client
        for _ in range(32):
            parent = self.frame.query_tree().parent
            if parent == self.root:
                break
            self.frame = parent
        else:
            raise Changed('The focused client has no visible private frame.')

    def focus(self):
        active = self.root.get_full_property(self.display.intern_atom('_NET_ACTIVE_WINDOW'), X.AnyPropertyType)
        focused = self.display.get_input_focus().focus
        return (int(active.value[0]) if active is not None and len(active.value) else 0, getattr(focused, 'id', 0))

    def client_bounds(self):
        origin = self.root.translate_coords(self.client, 0, 0)
        g = self.client.get_geometry()
        return origin.x, origin.y, g.width, g.height

    def begin_drag_visibility(self):
        """Under the X server grab, after checking the starting point and before the first native button press."""
        self.pre_press_windows = frozenset(w.id for w in self.root.query_tree().children)
        self.drag_feedback_window = None

    def drag_button_owned(self):
        return self.owned and self.button in (1, 2, 3)

    def _frame_below(self, feedback, x, y):
        children = self.root.query_tree().children
        if feedback not in children:
            return False
        for w in reversed(children[:children.index(feedback)]):
            if w.get_attributes().map_state != X.IsViewable:
                continue
            local = w.translate_coords(self.root, x, y)
            g = w.get_geometry()
            border = g.border_width
            if -border <= local.x < g.width + border and -border <= local.y < g.height + border:
                if w != self.frame:
                    return False
                for _ in range(32):
                    if w == self.client:
                        return True
                    w = w.translate_coords(self.root, x, y).child
                    if not w:
                        return False
                return False
        return False

    def _xdnd_feedback(self, target, x, y):
        """An owned drag may cross its own new protocol feedback, never another occluding window."""
        if not target or not self.drag_button_owned() or not self.pre_press_windows:
            return False
        if target.id in self.pre_press_windows or self.drag_feedback_window not in (None, target.id):
            return False
        try:
            if not target.get_attributes().override_redirect:
                return False
            d = self.display
            types = target.get_full_property(d.intern_atom('_NET_WM_WINDOW_TYPE'), Xatom.ATOM)
            if not types or list(types.value) != [d.intern_atom('_NET_WM_WINDOW_TYPE_DND')]:
                return False
            selection = d.get_selection_owner(d.intern_atom('XdndSelection'))
            if not selection or not d.has_extension('X-Resource'):
                return False
            resources = (self.client.id, target.id, selection.id)
            if not any(all((wid & ~c.resource_mask) == c.resource_base for wid in resources)
                       for c in d.res_query_clients().clients):
                return False
            g = target.get_geometry()
            if not (0 < g.width <= 128 and 0 < g.height <= 128):
                return False
            hotspot = target.translate_coords(self.root, *self.position)
            if not (-4 <= hotspot.x < g.width + 4 and -4 <= hotspot.y < g.height + 4):
                return False
            if not self._frame_below(target, x, y):
                return False
        except (error.XError, AttributeError):
            return False
        self.drag_feedback_window = target.id
        return True

    def visible(self, point):
        x, y = point
        target = self.root.translate_coords(self.root, x, y).child
        local = self.client.translate_coords(self.root, x, y)
        bounds = self.client.get_geometry()
        inside = 0 <= local.x < bounds.width and 0 <= local.y < bounds.height
        if not inside:
            raise Changed(f'({x}, {y}) on the screen is beside the window with the keyboard, which covers {x - local.x},{y - local.y} to '
                          f'{x - local.x + bounds.width},{y - local.y + bounds.height} of it.')
        if target != self.frame and not self._xdnd_feedback(target, x, y):
            raise Changed(f'Another window covers the one with the keyboard at ({x}, {y}) on the screen.')

    def check(self):
        changes = self.raw.drain()
        if self.owned and any(number == self.button for number, _ in changes):
            self.owned = False
            raise Changed('The button was changed by another input source; its current press belongs to that source.')
        p = self.root.query_pointer()
        held = {n for n, mask in enumerate(self.mask, 1) if p.mask & mask}
        if held != ({self.button} if self.owned else set()):
            raise Changed('Pointer button ownership changed.')
        if not self.focus_matches() or (self.position is not None and self.position != (p.root_x, p.root_y)):
            raise Changed('The foreground focus or pointer position changed during this gesture.')

    def focus_matches(self):
        """The same client has the keyboard. Which of its own windows holds it changes with a click: the window manager gives it to the
        client's outer window, and a GTK program passes it on to its inner one a moment later (2026-12-22: 12 of 30 quick clicks on one
        button were refused for it)."""
        active, focused = now = self.focus()
        if now == self.owner:
            return True
        if active != self.client.id or not focused:
            return False
        window = self.display.create_resource_object('window', focused)
        try:
            for _ in range(32):
                if window == self.client:
                    return True
                if not window or window == self.root:
                    return False
                window = window.query_tree().parent
        except error.XError:
            pass            # it is gone already
        return False

    def holds(self, pressed):
        """Whether a program holds the pointer. A button that is down holds it as well: then it is as it was before."""
        if not pressed:
            self.taken = program_holds(self.display)
        return self.taken

    def pointer(self):
        at = self.root.query_pointer()
        return at.root_x, at.root_y

    def move(self, point):
        self.check()
        self.visible(point)
        at = self.pointer() if self.holds(self.owned) else None
        move_to(self.display, self.root, point, at and (point[0] - at[0], point[1] - at[1]))
        self.position = point
        if not self.owned:
            self.receipt.update(phase='POINTER_MOVED', input_dispatched='POINTER_ONLY')
        self.display.sync()

    def press(self):
        self.check()
        self.visible(self.position)
        self.begin_drag_visibility()
        self.receipt.update(phase='UNKNOWN', input_dispatched='UNKNOWN')
        if self.before_press is not None:
            self.before_press()
        xtest.fake_input(self.display, X.ButtonPress, self.button)
        self.owned = True
        transitions = self.raw.drain()
        own_button = [kind for number, kind in transitions if number == self.button]
        if own_button != [xinput.RawButtonPress]:
            if len(own_button) > 1 or xinput.RawButtonRelease in own_button:
                self.owned = False
            raise Changed('The native button press could not be independently attributed.')
        self.receipt.update(phase='POST_INPUT', input_dispatched=True)

    def release_observed(self):
        """Preserve a single release across a synchronous WM grab. Never retry input."""
        with self.locked():
            done = self.release(defer=True)
        if done is not None:
            return done
        # Some WMs hold XI events until they process the press. They need the
        # server unlocked. A changed mask alone cannot prove which press ended.
        until = time.monotonic() + WM_S
        while time.monotonic() < until:
            with self.locked():
                events = [kind for n, kind in self.raw.drain() if n == self.button]
                if events:
                    return (events == [xinput.RawButtonRelease] and
                            not self.root.query_pointer().mask & self.mask[self.button-1])
            time.sleep(0.002)
        return False

    def release(self, *, defer=False):
        """Called under the private server grab, also on revocation. Never release a replacement press."""
        if not self.owned:
            return False
        try:
            changed = any(button == self.button for button, _ in self.raw.drain())
            if changed or not self.root.query_pointer().mask & self.mask[self.button-1]:
                return False
            xtest.fake_input(self.display, X.ButtonRelease, self.button)
            self.display.sync()
            if self.root.query_pointer().mask & self.mask[self.button-1]:
                if defer:
                    return None
                raise Changed('The release could not be confirmed.')
            return True
        finally:
            self.owned = False

    def wait_until(self, until, authorize):
        while True:
            authorize()
            self.check()
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(.035, remaining))


class PrivateClick(PrivatePointer):
    """Bind ordinary clicks to the actual hit window, including menus and inactive clients."""
    def hit_path(self, point):
        window = self.root
        path = []
        for _ in range(64):
            reply = window.translate_coords(self.root, *point)
            if not reply.same_screen:
                raise Changed('The target left the private screen.')
            if not reply.child:
                if not path:
                    raise Changed('The click would land on the bare root window.')
                return tuple(path)
            window = reply.child
            path.append(window.id)
        raise Changed('Could not bind the hit window for the click.')

    def initialize(self):
        self.observe_buttons()

    def bind(self, point):
        self.hit = self.hit_path(point)

    def visible(self, point):
        if self.hit_path(point) != self.hit:
            raise Changed('The window under the pointer changed before the click.')

    def focus_matches(self):
        target = self.focus()
        if target == self.owner:
            return True
        # A first click may activate the very same inactive client. Do not
        # accept a different window, keyboard focus, or popup on a later click.
        if (self.receipt.get('input_dispatched') is True and self.position is not None and
                all(wid in self.hit for wid in target) and self.hit_path(self.position) == self.hit):
            self.owner = target
            return True
        return False
