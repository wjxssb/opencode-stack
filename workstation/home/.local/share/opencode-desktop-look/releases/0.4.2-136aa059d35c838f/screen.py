"""What is on an X11 screen, read only: monitors, windows, pixels. Nothing here moves the pointer, types, focuses, raises or
changes a window. One connection per Screen; open one per call, so that a new X session is simply the next call's."""
import os
import re
import subprocess

from PIL import Image
from Xlib import X, display, error
from Xlib.ext import composite, randr, shape, xinput

MINIMIZED, FULLSCREEN = '_NET_WM_STATE_HIDDEN', '_NET_WM_STATE_FULLSCREEN'
MAXIMIZED = {'_NET_WM_STATE_MAXIMIZED_VERT', '_NET_WM_STATE_MAXIMIZED_HORZ'}
OWN = 'opencode-desktop-look'          # the class of the border that says what was looked at
MOST = 40_000_000                      # pixels of one picture
ODD = (error.XError, TypeError, ValueError, AttributeError, KeyError, UnicodeError)       # what a window's own strange properties make of reading them


class Refused(Exception):
    """Something stands against looking (or against this target); nothing was captured."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def session_display():
    """(DISPLAY, XAUTHORITY) of the user's own graphical session: as configured, else what the session told systemd."""
    name, auth = os.environ.get('OPENCODE_DESKTOP_DISPLAY'), os.environ.get('OPENCODE_DESKTOP_XAUTHORITY')
    if name:
        return name, auth
    known = {}
    try:
        told = subprocess.run(['/usr/bin/systemctl', '--user', 'show-environment'], capture_output=True, text=True, timeout=5).stdout
        known = dict(line.split('=', 1) for line in told.splitlines() if '=' in line)
    except (OSError, subprocess.SubprocessError):
        pass
    if known.get('XDG_SESSION_TYPE') == 'wayland' or known.get('WAYLAND_DISPLAY'):
        raise Refused('WAYLAND', 'The desktop runs on Wayland, where a program cannot read the screen this way. Nothing was captured.')
    if not known.get('DISPLAY'):
        raise Refused('NO_DESKTOP', 'No graphical session is running (nobody is logged in to a desktop). Nothing was captured.')
    return known['DISPLAY'], known.get('XAUTHORITY')


def inside(inner, outer):
    """The part of one box that lies in another, or None. Boxes are (x, y, width, height)."""
    x, y = max(inner[0], outer[0]), max(inner[1], outer[1])
    r, b = min(inner[0] + inner[2], outer[0] + outer[2]), min(inner[1] + inner[3], outer[1] + outer[3])
    return (x, y, r - x, b - y) if r > x and b > y else None


class Screen:
    def __init__(self, name=None, auth=None):
        if name is None:
            name, auth = session_display()
        # python-xlib reads XAUTHORITY from the environment when it connects, and nowhere else.
        before = os.environ.get('XAUTHORITY')
        try:
            if auth:
                os.environ['XAUTHORITY'] = auth
            self.d = display.Display(name)
        except (error.DisplayError, error.ConnectionClosedError, error.XauthError, error.XNoAuthError, OSError) as failure:
            raise Refused('NO_DESKTOP', f'The desktop ({name}) cannot be reached: {failure}. Nothing was captured.') from failure
        finally:
            if before is None:
                os.environ.pop('XAUTHORITY', None)
            else:
                os.environ['XAUTHORITY'] = before
        self.name, self.auth = name, auth
        # Errors of windows that go away while they are read come back on the calls that read them; the default prints to stderr.
        self.d.set_error_handler(lambda *_: None)
        self.root = self.d.screen().root

    def close(self):
        try:
            self.d.close()
        except (error.ConnectionClosedError, OSError):
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # ------------------------------------------------------------------ facts
    def prop(self, window, name):
        try:
            found = window.get_full_property(self.d.intern_atom(name), X.AnyPropertyType)
        except ODD:
            return []
        return found.value if found else []

    def atoms(self, window, name):
        out = set()
        for value in self.prop(window, name):
            try:
                out.add(self.d.get_atom_name(int(value)))
            except ODD:
                continue
        return out

    def size(self):
        g = self.root.get_geometry()
        return (0, 0, g.width, g.height)

    def monitors(self):
        """Left to right: {name, box, primary}."""
        out = []
        try:
            for m in randr.get_monitors(self.root).monitors:
                out.append({'name': self.d.get_atom_name(m.name), 'box': (m.x, m.y, m.width_in_pixels, m.height_in_pixels), 'primary': bool(m.primary)})
        except ODD:
            pass
        return sorted(out, key=lambda m: m['box'][:2]) or [{'name': 'screen', 'box': self.size(), 'primary': True}]

    def desktop(self):
        now = self.prop(self.root, '_NET_CURRENT_DESKTOP')
        return int(now[0]) if len(now) else None

    def workarea(self):
        """Where windows may be, without the top bar and the dock; None when nothing says."""
        areas = list(self.prop(self.root, '_NET_WORKAREA'))
        n = (self.desktop() or 0) * 4
        if len(areas) < n + 4:
            n = 0
        return tuple(int(v) for v in areas[n:n + 4]) if len(areas) >= 4 else None

    def scale(self):
        """1, or 2 on a 200 % screen, as the desktop tells applications."""
        raw = self.prop(self.root, 'RESOURCE_MANAGER')
        found = re.search(r'^Xft\.dpi:\s*(\d+)', raw.decode('latin-1') if isinstance(raw, bytes) else '', re.M)
        return max(1, min(3, round(int(found[1]) / 96))) if found else 1

    def wm_name(self):
        """The window manager's own name ("GNOME Shell"), or ''."""
        check = self.prop(self.root, '_NET_SUPPORTING_WM_CHECK')
        raw = self.prop(self.d.create_resource_object('window', int(check[0])), '_NET_WM_NAME') if len(check) else b''
        return bytes(raw).decode('utf-8', 'replace') if isinstance(raw, bytes) else ''

    def gnome(self):
        return self.wm_name() == 'GNOME Shell'

    def compositor(self):
        """Somebody composes the screen from the windows' own pictures: only then every window has a whole one."""
        owner = self.d.get_selection_owner(self.d.intern_atom(f'_NET_WM_CM_S{self.d.get_default_screen()}'))
        return bool(owner if isinstance(owner, int) else owner.id)

    def shell_open(self, windows):
        """The desktop's shell has the keyboard: one of its menus, previews, switchers, dialogs or its screenshot tool is open. It draws windows there, also
        minimised ones, and has no window of its own for that; the focus is then on its stage, which is as large as the screen."""
        focus = self.d.get_input_focus().focus
        xid = focus if isinstance(focus, int) else focus.id
        if xid in (0, 1) or any(xid == w['xid'] for w in windows):
            return False
        try:
            g, whole = self.d.create_resource_object('window', xid).get_geometry(), self.size()
        except ODD:
            return False
        return g.width >= whole[2] and g.height >= whole[3]

    def active(self):
        found = self.prop(self.root, '_NET_ACTIVE_WINDOW')
        return int(found[0]) if len(found) else 0

    def toplevel(self, window):
        """The window the desktop shows: the decoration around a client window, or the client itself."""
        seen = window
        for _ in range(8):
            parent = seen.query_tree().parent
            if not parent or parent == self.root or parent.id == self.root.id:
                return seen
            seen = parent
        return seen

    def pointer(self):
        """(x, y, the window of the desktop that a click there would reach now, what is held)."""
        p = self.root.query_pointer()
        return p.root_x, p.root_y, getattr(p.child, 'id', p.child) or 0, p.mask

    def layers(self, gnome):
        """The compositor's own windows: as large as the screen, and nobody's."""
        out, whole = {0}, self.size()
        if gnome:
            try:
                # No tree lists it. Given back when this connection ends; only where one is already in use: the first one to ask for it makes it cover the screen.
                out.add(self.root.composite_get_overlay_window().overlay_window.id)
            except ODD:
                pass
        for child in self.root.query_tree().children:
            try:
                if child.get_attributes().override_redirect and inside(tuple(getattr(child.get_geometry(), k) for k in ('x', 'y', 'width', 'height')), whole) == whole and not self.prop(child, 'WM_CLASS') and not self.prop(child, '_NET_WM_PID'):
                    out.add(child.id)
            except error.XError:
                continue
        return out

    def taken(self, keycode, mask):
        """Somebody holds that combination of keys for the whole screen (the desktop, a program's own hot key): it goes to them, whatever has the keyboard."""
        major = self.d.display.get_extension_major(xinput.extname)
        xinput.XIQueryVersion(display=self.d.display, opcode=major, major_version=2, minor_version=2)
        keyboard = next((d.deviceid for d in self.d.xinput_query_device(xinput.AllMasterDevices).devices if d.use == xinput.MasterKeyboard), 3)
        got = self.root.xinput_grab_keycode(keyboard, X.CurrentTime, keycode, xinput.GrabModeAsync, xinput.GrabModeAsync, True, xinput.KeyPressMask, (mask,))
        if not len(got.modifiers):
            self.root.xinput_ungrab_keycode(keyboard, keycode, (mask,))
            self.d.sync()
        return bool(len(got.modifiers))

    def beneath(self, x, y, skip):
        """The window of the desktop at a point, without the ones in `skip` (a picture that is dragged along) and the compositor's own."""
        layers = self.layers(False)
        for child in reversed(self.root.query_tree().children):
            if child.id in skip or child.id in layers:
                continue
            try:
                g = child.get_geometry()
                if g.x <= x < g.x + g.width and g.y <= y < g.y + g.height and child.get_attributes().map_state == X.IsViewable:
                    return child.id
            except error.XError:
                continue
        return 0

    def grabbed(self):
        """Somebody holds the mouse (a menu, the overview, a window switcher, a drag): a click goes to them, whatever window the pointer is in. Found out by
        trying to hold it for no time; nothing is held afterwards."""
        got = self.root.grab_pointer(True, 0, X.GrabModeAsync, X.GrabModeAsync, X.NONE, X.NONE, X.CurrentTime)
        if got == X.GrabSuccess:
            self.d.ungrab_pointer(X.CurrentTime)
            self.d.sync()
        return got != X.GrabSuccess

    def held(self):
        """A key or a button is down."""
        return bool(self.root.query_pointer().mask & (X.Button1Mask | X.Button2Mask | X.Button3Mask | X.ShiftMask | X.ControlMask | X.Mod1Mask | X.Mod4Mask)) or any(self.d.query_keymap())

    def focus(self):
        """The windows that a key would reach now: the one that has the keyboard, and those it lies in."""
        found = self.d.get_input_focus().focus
        out = []
        while not isinstance(found, int) and found.id != self.root.id and len(out) < 8:
            out.append(found.id)
            try:
                found = found.query_tree().parent or 0
            except error.XError:
                break
        return out

    def window(self, xid, active=None, desktop=None):
        """One application window. `unsure`: it is there, but what it is cannot be read (then it counts as one that must not be shown)."""
        w = self.d.create_resource_object('window', int(xid))
        g, at = w.get_geometry(), self.root.translate_coords(w, 0, 0)          # these two fail when the window is gone
        active, desktop = self.active() if active is None else active, self.desktop() if desktop is None else desktop
        unsure = False
        # GTK draws its own shadow inside its window; a plain window has its title bar around it.
        shadow, frame = list(self.prop(w, '_GTK_FRAME_EXTENTS')), list(self.prop(w, '_NET_FRAME_EXTENTS'))
        x, y, width, height = at.x, at.y, g.width, g.height
        if len(shadow) == 4 and any(shadow):
            left, right, top, bottom = (int(v) for v in shadow)
            x, y, width, height = x + left, y + top, width - left - right, height - top - bottom
        elif len(frame) == 4:
            left, right, top, bottom = (int(v) for v in frame)
            x, y, width, height = x - left, y - top, width + left + right, height + top + bottom
        title = ''
        try:
            raw = self.prop(w, '_NET_WM_NAME')
            raw = raw if isinstance(raw, bytes) and raw else w.get_wm_name() or ''
            title = raw if isinstance(raw, str) else bytes(raw).decode('utf-8', 'replace')
        except ODD:
            unsure = True
        try:
            classes = [str(c) for c in w.get_wm_class() or ()]
        except ODD:
            classes, unsure = [], True
        grouped = False
        try:
            above = w.get_wm_transient_for()
            transient, grouped = (above.id, False) if above and above.id != self.root.id else (0, bool(above))
        except ODD:
            transient = 0
        leader = self.prop(w, 'WM_CLIENT_LEADER')
        pid, on, role = self.prop(w, '_NET_WM_PID'), self.prop(w, '_NET_WM_DESKTOP'), self.prop(w, 'WM_WINDOW_ROLE')
        states, kinds = self.atoms(w, '_NET_WM_STATE'), self.atoms(w, '_NET_WM_WINDOW_TYPE')
        elsewhere = len(on) > 0 and desktop is not None and int(on[0]) not in (desktop, 0xFFFFFFFF)
        try:
            viewable = w.get_attributes().map_state == X.IsViewable
        except ODD:
            viewable, unsure = True, True
        return {'xid': w.id, 'app': classes[-1] if classes else '', 'classes': classes, 'title': title, 'pid': int(pid[0]) if len(pid) else 0, 'transient': transient, 'grouped': grouped, 'leader': int(leader[0]) if len(leader) else 0, 'unsure': unsure, 'role': role.decode('latin-1') if isinstance(role, bytes) else '',
                'box': (x, y, max(1, width), max(1, height)), 'outer': (at.x, at.y, g.width, g.height), 'shown': viewable and MINIMIZED not in states and not elsewhere, 'minimized': MINIMIZED in states, 'elsewhere': elsewhere,
                'active': w.id == active, 'fullscreen': FULLSCREEN in states, 'maximized': MAXIMIZED <= states, 'background': '_NET_WM_WINDOW_TYPE_DESKTOP' in kinds}

    def windows(self):
        """The applications' windows, back to front. Refused when nothing lists them: then nothing can tell what is hidden, either."""
        stack = self.prop(self.root, '_NET_CLIENT_LIST_STACKING')
        if not len(stack) and not self.prop(self.root, '_NET_SUPPORTING_WM_CHECK'):
            raise Refused('NO_WINDOW_LIST', 'The desktop does not say which windows are open (its shell may be restarting). Nothing was captured; try again in a moment.')
        active, desktop, out = self.active(), self.desktop(), []
        for xid in stack:
            try:
                out.append(self.window(xid, active, desktop))
            except error.XError:
                continue        # it closed meanwhile: it has no geometry any more
        return out

    def popups(self):
        """Menus, tooltips (`tip`) and the like: windows no window manager lists, over the rest."""
        out, scale = [], self.scale()
        for child in self.root.query_tree().children:
            try:
                a = child.get_attributes()
                if a.map_state != X.IsViewable or not a.override_redirect or a.win_class != X.InputOutput:
                    continue
                g = child.get_geometry()
            except error.XError:
                continue
            pid, classes, title, transient = self.prop(child, '_NET_WM_PID'), [], '', 0
            try:
                classes = [str(c) for c in child.get_wm_class() or ()]
                name = child.get_wm_name() or ''
                title = name if isinstance(name, str) else bytes(name).decode('utf-8', 'replace')
                above = child.get_wm_transient_for()
                transient = above.id if above else 0
            except ODD:
                pass
            kinds = {k.removeprefix('_NET_WM_WINDOW_TYPE_').lower() for k in self.atoms(child, '_NET_WM_WINDOW_TYPE')}
            # GTK 4 calls its tooltips menus; its menus have a shadow around them and are never that low.
            tip = 'tooltip' in kinds or (kinds == {'menu'} and g.height < 64 * scale)
            out.append({'xid': child.id, 'kinds': kinds, 'tip': tip, 'own': OWN in classes, 'classes': classes, 'app': classes[-1] if classes else '', 'title': title, 'pid': int(pid[0]) if len(pid) else 0, 'transient': transient, 'box': (g.x, g.y, g.width, g.height)})
        return out

    def modifier_held(self):
        """Alt or Super is held down: the window switchers are open as long as one is."""
        down = self.d.query_keymap()
        return any(code and down[code // 8] >> (code % 8) & 1 for n, codes in enumerate(self.d.get_modifier_mapping()) if n in (X.Mod1MapIndex, X.Mod4MapIndex) for code in codes)

    def opaque(self, found):
        """Where a window certainly hides what is behind it: nowhere when that is not certain (an alpha channel, an opacity, a shape)."""
        try:
            w = self.d.create_resource_object('window', found['xid'])
            top = self.toplevel(w)
            for one in (w, top):
                if len(self.prop(one, '_NET_WM_WINDOW_OPACITY')) or shape.query_extents(one).bounding_shaped:
                    return []
            g = w.get_geometry()
            if g.depth == 24:
                return [inside(found['outer'], found['box']) or found['outer']]
            region = [int(v) for v in self.prop(w, '_NET_WM_OPAQUE_REGION')]
            return [(found['outer'][0] + region[i], found['outer'][1] + region[i + 1], region[i + 2], region[i + 3]) for i in range(0, len(region) - 3, 4)]
        except ODD:
            return []

    # ------------------------------------------------------------------ pixels
    def grab(self, box):
        """What the screen shows there now."""
        x, y, width, height = box
        if width * height > MOST:
            raise Refused('TOO_LARGE', f'{width}x{height} pixels are too many for one look. Name a monitor, a window or a region.')
        raw = self.root.get_image(x, y, width, height, X.ZPixmap, 0xffffffff)
        return rgb(raw, width, height)

    def grab_window(self, found):
        """A window's own picture, whole even where others cover it. Not where it is minimised: there is none then."""
        if not found['shown']:
            why = 'is minimised' if found['minimized'] else 'is on another workspace' if found['elsewhere'] else 'is not shown'
            raise Refused('NOT_SHOWN', f"The window {label(found)} {why}; it has no picture now. Ask the user to bring it up, or look at something else.")
        if found['box'][2] * found['box'][3] > MOST:
            raise Refused('TOO_LARGE', f"The window {label(found)} has too many pixels for one look. Look at regions of the screen.")
        if not self.compositor():
            # Without one, a covered window has no picture of its own: what would come is what stands in front of it.
            windows = self.windows()
            at = next((i for i, w in enumerate(windows) if w['xid'] == found['xid']), len(windows))
            front = [w for w in windows[at + 1:] if w['shown'] and not w['background']] + [p for p in self.popups() if not p['own']]
            part = inside(found['box'], self.size())
            if not part or part != tuple(found['box']) or any(inside(w['box'], part) for w in front):
                raise Refused('COVERED', f"The window {label(found)} is covered or partly off the screen, and this desktop has no compositor that keeps a whole picture of it. Ask the user to bring it to the front, or look at the region.")
            return self.grab(part)
        top = self.toplevel(self.d.create_resource_object('window', found['xid']))
        pixmap = None
        try:
            # Automatic redirection is this client's own wish; the compositor's is untouched and nothing is redrawn elsewhere.
            trap = error.CatchError()
            top.composite_redirect_window(composite.RedirectAutomatic, onerror=trap)
            self.d.sync()
            if trap.get_error():
                raise Refused('NO_PICTURE', f'The window {label(found)} cannot be read on this screen.')
            g = top.get_geometry()
            trap = error.CatchError()
            pixmap = top.composite_name_window_pixmap(onerror=trap)
            self.d.sync()
            if trap.get_error():
                pixmap.display.free_resource_id(pixmap.id)
                pixmap = None
                raise Refused('NO_PICTURE', f'The window {label(found)} has no picture now (it may just have closed).')
            p = pixmap.get_geometry()
            image = rgb(pixmap.get_image(0, 0, p.width, p.height, X.ZPixmap, 0xffffffff), p.width, p.height)
            at = self.root.translate_coords(top, 0, 0)
            x, y, width, height = found['box']
            # The pixmap has the window's border around it; the box is the part a person sees (no shadow).
            left, upper = x - at.x + g.border_width, y - at.y + g.border_width
            crop = inside((left, upper, width, height), (0, 0, p.width, p.height))
            return image.crop((crop[0], crop[1], crop[0] + crop[2], crop[1] + crop[3])) if crop else image
        except error.XError as failure:
            raise Refused('NO_PICTURE', f'The window {label(found)} went away while it was read.') from failure
        finally:
            if pixmap is not None:
                pixmap.free(onerror=error.CatchError())
            top.composite_unredirect_window(composite.RedirectAutomatic, onerror=error.CatchError())
            self.d.sync()


def rgb(raw, width, height):
    if raw.depth not in (24, 32) or len(raw.data) != width * height * 4:
        raise Refused('PIXEL_FORMAT', f'The screen has {raw.depth}-bit pixels, which this cannot read.')
    return Image.frombytes('RGB', (width, height), raw.data, 'raw', 'BGRX')


def clean(text, most=78):
    """One line: a title or a class must not be able to write lines of its own into an answer."""
    text = ' '.join(re.sub(r'[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]', ' ', str(text)).split())
    return text[:most - 1] + '…' if len(text) > most else text


def label(found):
    app, title = clean(found['app'], 48), clean(found['title'])
    return f'{app or "window"} “{title}”' if title else (app or 'window')
