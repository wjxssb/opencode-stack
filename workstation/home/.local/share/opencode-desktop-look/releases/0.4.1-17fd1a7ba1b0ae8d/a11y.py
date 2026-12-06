"""What the accessibility tree (AT-SPI) says, read only. In its own process, because an application that does not answer must not hold up a look.
   a11y.py <json>  with one of
     {"words": {"pid": n, "title": "…", "popups": [[w, h], …]}}  the words and the operable parts of one window (of exactly that title)
     {"words": {"pid", "title", "popups", "menus": true}}        those of its program's open menus only
     {"words": {"app": "gnome-shell", "box": [x, y, w, h]}}      those that lie there
     {"find": {"pid" or "app", "path": [n, …], "popups": …}}     one part again, by its place in the tree
     {"hit": {"pid", "title", "box", "outer", "popups": [[x, y, w, h], …], "x", "y"}}   what the program itself says is at that point of the screen
     {"focus": {"pid" or "app"}}                                 the part that has the keyboard
     {"at": {"app": "gnome-shell", "x": n, "y": n}}              the parts that contain a point, the smallest first (not containers)
     {"frames": [pid, …]}                                        the names of these programs' windows
     {"shell": {"names": ["…"]}}                                 GNOME Shell: is a password being asked for, and does it show one of these names?
Prints one JSON object. What stands in a field that can be edited is never read, hidden or not: the picture shows what a person may see of it.
A part's `box` is on the screen (in the application's own pixels); with `relative`, within its window, or within the menu of the size `root`. `point` is in it,
and the application itself confirmed that (GTK 4 tells places that are some pixels off, and those of menus without where the menu is)."""
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from places import alike, fit      # noqa: E402

QUIET = {'filler', 'panel', 'scroll pane', 'viewport', 'separator', 'split pane', 'redundant object', 'unknown', 'invalid', 'application', 'frame', 'window', 'section', 'scroll bar', 'glass pane', 'layered pane', 'root pane', 'grouping', 'landmark', 'document web', 'internal frame', 'static'}
TEXTUAL = {'paragraph', 'label', 'heading', 'status bar'}       # not what may hold a field: a password row tells its field's text as its own
BUTTONS = {'push button', 'button', 'toggle button'}
OPERABLE = BUTTONS | {'check box', 'radio button', 'menu item', 'check menu item', 'radio menu item', 'combo box', 'entry', 'text', 'password text', 'slider', 'spin button', 'link', 'list item', 'page tab', 'switch', 'icon', 'table cell', 'tree item', 'menu', 'list box'}
STATES = (('CHECKED', 'checked'), ('SELECTED', 'selected'), ('PRESSED', 'pressed'), ('EXPANDED', 'open'), ('FOCUSED', 'focused'))
ITEMS = {'menu item', 'check menu item', 'radio menu item'}
NAMED = BUTTONS | {'check box', 'radio button', 'menu item', 'check menu item', 'radio menu item', 'list item', 'switch', 'link', 'page tab'}
# What stands at a field in which a secret is typed. Some toolkits do not say that such a field hides what is typed (GTK 4's entry, zenity's, libadwaita's row).
SECRET = re.compile(r'密码|口令|密碼|通行码|安全码|passwor[dt]|pass ?phrase|passcode|passwd|\bpin\b|mot de passe|contrase|kennwort|passwort|パスワード|暗証|비밀번호|парол|senha|\bcvv\b|\bcvc\b', re.I)
SCROLLED = {'scroll pane', 'viewport', 'scroll area'}
LINES, CHARS, NODES = 90, 5000, 2500
NEAR = ((0, 0), (-5, -5), (-10, -5), (-10, -10), (-15, -10), (-20, -10), (-20, -20), (-30, -20), (-30, -30))


class Where:
    """Around a part: whose hit test tells (GTK 4), its open menu's box, its scrolled area, and the box in which it can be seen."""

    def __init__(self, node, menu=None, scroll=None, seen=None):
        self.node, self.menu, self.scroll, self.seen = node, menu, scroll, seen


def overlap(a, b):
    x, y = max(a[0], b[0]), max(a[1], b[1])
    r, l = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x, y, r - x, l - y) if r > x and l > y else None


def main(asked):
    from gi.repository import GLib
    from atspi_bus import connect
    Atspi = connect(500)        # never libatspi: it asks every application for its whole cache, and that killed GNOME Shell (atspi_bus.py)
    desktop, S, WINDOW, SCREEN = Atspi.get_desktop(0), Atspi.StateType, Atspi.CoordType.WINDOW, Atspi.CoordType.SCREEN

    def processes(name):
        """Who is called that: a program that hangs would not answer when asked for its name."""
        out = set()
        for entry in Path('/proc').iterdir():
            try:
                if entry.name.isdigit() and (entry / 'comm').read_text().strip() == name[:15]:
                    out.add(int(entry.name))
            except OSError:
                continue
        return out

    def apps(name=None, pid=None):
        pids = {pid} if pid else processes(name)
        for i in range(desktop.get_child_count()):
            try:
                app = desktop.get_child_at_index(i)
                if app is not None and app.get_process_id() in pids:        # the bus tells the process, not the program
                    yield app
            except GLib.Error:
                continue

    def children(node, most=400):
        for i in range(min(node.get_child_count(), most)):
            try:
                child = node.get_child_at_index(i)
            except GLib.Error:
                continue
            if child is not None:
                yield i, child

    def showing(node):
        states = node.get_state_set()
        return states.contains(S.SHOWING) and states.contains(S.VISIBLE), states

    def within(app):
        """GTK 4 does not know where its windows are: it tells places within them, and [0, 0] for the screen."""
        return WINDOW if (app.get_toolkit_name() or '').lower().startswith('gtk') and (app.get_toolkit_version() or '')[:1] in '456789' else SCREEN

    def place(node, kind):
        try:
            e = node.get_extents(kind)
        except (GLib.Error, AttributeError):
            return None
        return (e.x, e.y, e.width, e.height) if e.width > 0 and e.height > 0 and abs(e.x) < 1 << 20 and abs(e.y) < 1 << 20 else None

    def name_of(node):
        return ' '.join((node.get_name() or '').split())

    def called(node, role):
        """Its name; of a button without one, what is written on it."""
        name = name_of(node)
        if name or role not in NAMED:
            return name
        words, queue, n = [], [(node, 0)], 0
        while queue and n < 24 and len(words) < 3:
            one, depth = queue.pop(0)
            n += 1
            try:
                if one.get_role_name() == 'label' and showing(one)[0] and name_of(one):
                    words.append(name_of(one))
                if depth < 4:
                    queue.extend((c, depth + 1) for _, c in children(one, 8))
            except GLib.Error:
                continue
        return ' '.join(words)[:120]

    def keys(node, role):
        """The keys of a menu's item ("V, Delete"): GTK 4 tells them where it tells no name."""
        if role not in ITEMS:
            return ''
        try:
            action = node.get_action_iface()
            told = Atspi.Action.get_key_binding(action, 0) if action and Atspi.Action.get_n_actions(action) else ''
        except (GLib.Error, AttributeError):
            return ''
        return ', '.join(k for k in (told or '').split(';') if k and k != '(null)')[:60]

    def words_in(top, without, most=120):
        """[(role, name, node)] of the labels and fields under a part, without one branch of it; and whether that is all."""
        out, stack, n = [], [c for _, c in children(top, 80)], 0
        while stack and n < most:
            node = stack.pop(0)
            n += 1
            try:
                if node == without or not showing(node)[0]:
                    continue
                role = node.get_role_name()
                if role in ('label', 'static', 'heading', 'paragraph', 'caption', 'table cell') and name_of(node):
                    out.append((role, name_of(node), node))
                elif node.get_state_set().contains(S.EDITABLE) or role in ('entry', 'password text'):
                    out.append(('field', name_of(node), node))
                    continue
                stack.extend(c for _, c in children(node, 80))
            except GLib.Error:
                continue
        return out, not stack

    def secret(node, role=None):
        """A secret is typed there: it says so itself, or the label that belongs to it (left of it, or above) says so; in a window of one field, any words."""
        role = role or node.get_role_name()
        if role == 'password text':
            return True
        try:
            said = [name_of(node), node.get_description() or '', (node.get_attributes() or {}).get('placeholder-text') or '']
            for relation in node.get_relation_set() or []:
                said += [name_of(relation.get_target(i)) for i in range(relation.get_n_targets())]
            own, one, found, whole, title = place(node, SCREEN), node, [], False, ''
            if own is None or own[:2] == (0, 0):
                own = place(node, WINDOW) or own
            for depth in range(12):
                parent = one.get_parent()
                if parent is None or parent.get_role_name() == 'application':
                    break
                if depth < 2 and parent.get_role_name() not in ('frame', 'window', 'dialog'):
                    said.append(name_of(parent))        # a row of a list says what it is for
                more, whole = words_in(parent, one)
                found += more
                one, title = parent, name_of(parent)
                if len(found) > 60 or not whole:
                    break
            if whole and not any(kind == 'field' for kind, _, _ in found):
                said += [title, *(name for _, name, _ in found)]
            elif own:
                left, above = [], []
                for kind, name, label in found:
                    at = place(label, SCREEN)
                    at = place(label, WINDOW) if at is None or at[:2] == (0, 0) else at
                    if kind == 'field' or at is None:
                        continue
                    if abs((at[1] + at[3] / 2) - (own[1] + own[3] / 2)) <= max(at[3], own[3]) / 2 + 6 and at[0] + at[2] <= own[0] + 14:
                        left.append((own[0] - at[0] - at[2], name))
                    elif at[1] + at[3] <= own[1] + 10 and own[1] - at[1] - at[3] <= 48 and at[0] < own[0] + own[2] and own[0] < at[0] + at[2]:
                        above.append((own[1] - at[1] - at[3], name))
                said += [min(some)[1] for some in (left or above,) if some]
        except GLib.Error:
            return True
        return any(SECRET.search(s[:200]) for s in said if s)

    def near(node):
        """What stands beside a part, in its row or its dialog: the closest words around it, not its own."""
        one = node
        for _ in range(7):
            parent = one.get_parent()
            if parent is None or parent.get_role_name() in ('application', 'menu bar', 'tool bar'):
                break
            found, whole = words_in(parent, one, 60)
            names = [name for kind, name, _ in found if kind != 'field' and not re.fullmatch(r'[\d\s:.,%/()–-]+', name)]
            if len(names) > 8 or not whole:
                break
            if names:
                return [n[:80] for n in names[:3]]
            one = parent
        return []

    def buttons(node):
        """The names of the buttons of the dialog a part is in, or of its window: Return presses one of them."""
        one, top = node, None
        for _ in range(40):
            if one is None or one.get_role_name() == 'application':
                break
            top = one
            if one.get_role_name() in ('dialog', 'alert'):
                break
            one = one.get_parent()
        stack, n, names = [top] if top is not None else [], 0, []
        while stack and n < 400 and len(names) < 60:
            node = stack.pop()
            n += 1
            try:
                if node != top and not showing(node)[0]:
                    continue
                role = node.get_role_name()
                if role in BUTTONS:
                    names.append(called(node, role)[:80])
                stack.extend(c for _, c in children(node, 60))
            except GLib.Error:
                continue
        return [x for x in names if x]

    def menu_of(node, kind, popups):
        """(the part itself, its own box) when it is a menu of GTK 4's that the screen shows as one of these windows."""
        if kind != WINDOW or not popups:
            return None
        try:
            own, e = node.get_extents(WINDOW), node.get_extents(Atspi.CoordType.PARENT)
        except (GLib.Error, AttributeError):
            return None
        box = (own.x, own.y, own.width, own.height)
        return Where(node, box, None, box) if (e.x, e.y) == (0, 0) and any(alike((own.width, own.height), p) for p in popups) else None

    def deeper(node, role, kind, root):
        """`root` for what lies in a part: a scrolled area remembers itself, and shows only what lies in it."""
        if root is None or role not in SCROLLED:
            return root
        at = place(node, kind)
        return Where(root.node, root.menu, node if role == 'scroll pane' else root.scroll, overlap(at, root.seen) if at and root.seen else root.seen)

    pinned_before = []

    def pinned(area, root):
        """A scrolled area is where it says it is, give or take a few pixels: its window's own hit test finds it, or something of exactly its place, just inside
        its left and its upper edge, and not just outside them."""
        for one, answer in pinned_before:
            if one == area:
                return answer
        x, y, w, h = place(area, WINDOW) or (0, 0, 0, 0)

        def there(px, py):
            one = root.node.get_accessible_at_point(px, py, WINDOW)
            for _ in range(40):
                if one is None or one == root.node:
                    return False
                if one == area or place(one, WINDOW) == (x, y, w, h):
                    return True
                one = one.get_parent()
            return False
        answer = w > 40 and h > 40 and there(x + 10, y + h // 2) and there(x + w // 2, y + 10) and not there(x - 6, y + h // 2) and not there(x + w // 2, y - 6)
        pinned_before.append((area, answer))
        return answer

    def same(a, b):
        for _ in range(40):
            if a is None:
                return False
            if a == b:
                return True
            a = a.get_parent()
        return False

    def spot(node, at, root, kind):
        """A point that is in the part and can be seen, as the application itself says; None when it does not."""
        seen = overlap(at, root.seen) if root and root.seen else at
        if seen is None or min(seen[2:]) < 5:
            return None
        middle = (seen[0] + seen[2] // 2, seen[1] + seen[3] // 2)
        if kind != WINDOW:
            return middle
        if root is None or root.node is None:
            return None
        limit = root.seen or (-1 << 20, -1 << 20, 1 << 21, 1 << 21)
        points = [(middle[0] + dx, middle[1] + dy) for dx, dy in NEAR]
        points = [p for p in points if at[0] - 30 <= p[0] < at[0] + at[2] and at[1] - 30 <= p[1] < at[1] + at[3] and limit[0] <= p[0] < limit[0] + limit[2] and limit[1] <= p[1] < limit[1] + limit[3]]
        try:
            for point in points:
                if same(root.node.get_accessible_at_point(*point, WINDOW), node):
                    return point
            # An overlay may stand before everything in a window's hit test (Files' empty page): then the scrolled area itself is asked, when its own place is certain.
            if root.scroll is not None and root.menu is None and min(at[2:]) >= 24 and pinned(root.scroll, root):
                for point in points:
                    if same(root.scroll.get_accessible_at_point(*point, WINDOW), node):
                        return point
        except GLib.Error:
            pass
        return None

    def put(node, kind, root):
        """{'box', 'point', 'root'} of a part: within its window or menu for GTK 4, on the screen for others."""
        at = place(node, kind)
        if at is None:
            return {'box': None, 'point': None, 'root': None}
        point = spot(node, at, root, kind)
        if root and root.menu:
            x, y, w, h = root.menu
            return {'box': (at[0] - x, at[1] - y, at[2], at[3]), 'point': point and (point[0] - x, point[1] - y), 'root': (w, h)}
        return {'box': at, 'point': point, 'root': None}

    def told(node, path, kind, root=None):
        shown, states = showing(node)
        role = node.get_role_name()
        editable = states.contains(S.EDITABLE)
        return {'role': role, 'name': called(node, role), 'keys': keys(node, role), **put(node, kind, root), 'path': path, 'showing': shown, 'usable': states.contains(S.SENSITIVE) or states.contains(S.ENABLED),
                'editable': editable, 'password': role == 'password text' or ((editable or role in ('text', 'entry')) and secret(node, role)), 'states': [word for state, word in STATES if states.contains(getattr(S, state))],
                **marks(node, role, editable)}

    def page_url(node):
        """The address of the web page a text field is in (its document's DocURL), '' when none tells (act: a notebook or a
        page of this computer runs code on a key)."""
        one = node
        try:
            for _ in range(40):
                if one is None or one.get_role_name() in ('application', 'frame', 'window'):
                    return ''
                if one.get_role_name() == 'document web':
                    document = one.get_document_iface()
                    return (Atspi.Document.get_document_attribute_value(document, 'DocURL') or '')[:300] if document else ''
                one = one.get_parent()
        except (GLib.Error, AttributeError, TypeError):
            pass
        return ''

    def page_of(node):
        """What a clicked part says of the page it is in (act.Actor.can_run: a notebook's toolbar is jp-…, a code editor's
        field cm-content): the element classes of it and of a few of its parents, and the page's address. One object at a
        time, as everything here; nothing of a page that is no web page."""
        classes, one = [], node
        try:
            for _ in range(6):
                if one is None or one.get_role_name() in ('application', 'frame', 'window', 'document web'):
                    break
                attributes = one.get_attributes() or {}
                classes.append(' '.join(str(attributes.get(k) or '') for k in ('class', 'tag', 'xml-roles')).strip())
                one = one.get_parent()
        except (GLib.Error, AttributeError, TypeError):
            pass
        return {'classes': ' '.join(c for c in classes if c)[:400], 'url': page_url(node)}

    def marks(node, role, editable):
        """What a text field says of itself beyond its name (act.Actor.no_terminal: xterm.js's field is an entry whose class
        is xterm-helper-textarea): its description and its element's class and tag, as Chromium tells them."""
        if not (editable or role in ('entry', 'text', 'terminal', 'paragraph', 'document text')):
            return {}
        try:
            attributes = node.get_attributes() or {}
            return {'description': (node.get_description() or '')[:200], 'classes': ' '.join(str(attributes.get(k) or '') for k in ('class', 'tag', 'xml-roles'))[:200]}
        except (GLib.Error, AttributeError, TypeError):
            return {}

    if 'frames' in asked:
        out = {}
        for pid in asked['frames']:
            names = []
            for app in apps(pid=pid):
                for _, child in children(app, 200):
                    try:
                        names.append(child.get_name() or '')
                    except GLib.Error:
                        continue
            out[str(pid)] = names
        return {'frames': out}
    if 'shell' in asked:
        names = {' '.join(n.split()) for n in asked['shell'].get('names', [])} - {''}

        def alike_name(label):
            # A banner says a title in a sentence, and the shell cuts very long titles or adds a host's name.
            return any(n == label or (len(n) >= 4 and n in label) or (len(label) >= 100 and n.startswith(label[:100])) for n in names)
        stack = [(a, False) for a in apps(name='gnome-shell')]
        end, nodes = time.monotonic() + asked['shell'].get('seconds', 1.5), 0
        out = {'known': bool(stack), 'password': False, 'named': False}
        while stack and time.monotonic() < end and nodes < 6000:
            node, dialog = stack.pop()
            nodes += 1
            try:
                role = node.get_role_name()
                shown, states = showing(node)
                if role not in ('application', 'window', 'frame') and not shown:
                    continue
                dialog = dialog or role == 'dialog'
                # With its eye pressed, a password's field is a text like any other: in a dialog of the shell, every field counts.
                out['password'] = out['password'] or role == 'password text' or (dialog and states.contains(S.EDITABLE))
                if names:
                    label = name_of(node)
                    # A dock's icon is a button of that very name; a preview, a switcher, a banner and a list have labels.
                    if label and not (role in BUTTONS and label in names) and alike_name(label):
                        out['named'] = True
                stack.extend((c, dialog) for _, c in children(node, 200))
            except GLib.Error:
                continue
        return {**out, 'whole': not stack, 'nodes': nodes}
    if 'find' in asked:
        want, popups = asked['find'], asked['find'].get('popups') or []
        for app in apps(name=want.get('app'), pid=want.get('pid')):
            node, kind, frame, root = app, within(app), None, None
            try:
                for depth, i in enumerate(want['path']):
                    node = node.get_child_at_index(i)
                    if node is None:
                        break
                    if depth == 0:
                        frame = place(node, kind)
                        root = Where(node if kind == WINDOW else None, None, None, frame if want.get('pid') else None)
                    elif depth < len(want['path']) - 1:
                        root = menu_of(node, kind, popups) or deeper(node, node.get_role_name(), kind, root)
                if node is not None:
                    beside = []
                    for path in want.get('near') or []:
                        one = app
                        for i in path:
                            one = one.get_child_at_index(i) if one is not None else None
                        beside.append(called(one, one.get_role_name()) if one is not None else None)
                    return {'part': told(node, want['path'], kind, root), 'frame': frame, 'relative': kind == WINDOW, 'near': beside}
            except GLib.Error:
                continue
        return {'part': None}
    if 'hit' in asked:
        want, popups, hit, kind, unsure = asked['hit'], asked['hit'].get('popups') or [], None, SCREEN, False
        at = (want['x'], want['y'])
        over = next((p for p in reversed(popups) if p[0] <= at[0] < p[0] + p[2] and p[1] <= at[1] < p[1] + p[3]), None)
        end = time.monotonic() + 1.5
        for app in apps(pid=want['pid']):
            kind, tops = within(app), [c for _, c in children(app, 60)]
            frames = [t for t in tops if (t.get_name() or '') == want['title']]
            unsure = (app.get_toolkit_name() or '').lower().startswith(('gtk', 'gail', 'qt'))       # it tells of itself: what it does not tell now is not certain
            if kind == WINDOW and over:
                stack = list(tops)
                while stack and hit is None and time.monotonic() < end:
                    node = stack.pop()
                    if not showing(node)[0] and node not in tops:
                        continue
                    own = menu_of(node, kind, [over[2:]])
                    if own:
                        scale = next(k for k in (1, 2, 3) if alike(own[1][2:], over[2:], k))
                        hit = node.get_accessible_at_point(own[1][0] + (at[0] - over[0]) // scale, own[1][1] + (at[1] - over[1]) // scale, WINDOW)
                        break
                    stack.extend(c for _, c in children(node))
            elif over or len(frames) == 1:
                found = fit(place(frames[0], kind), kind == WINDOW, want['box'], want['outer']) if len(frames) == 1 else None
                scale, dx, dy = found or (1, 0, 0)
                point = (round((at[0] - dx) / scale), round((at[1] - dy) / scale))
                if kind == WINDOW:
                    hit = frames[0].get_accessible_at_point(*point, WINDOW) if found else None
                elif over:
                    # Its items stand in the tree of the window they belong to, or in a window without a name.
                    stack = list(tops)
                    while stack and hit is None and time.monotonic() < end:
                        node = stack.pop()
                        if node not in tops and not showing(node)[0]:
                            continue
                        seen = place(node, SCREEN) if node.get_role_name() in ITEMS else None
                        if seen and seen[0] <= point[0] < seen[0] + seen[2] and seen[1] <= point[1] < seen[1] + seen[3]:
                            hit = node
                        stack.extend(c for _, c in children(node))
                elif found:
                    for top in frames:
                        seen = place(top, SCREEN)
                        if seen and seen[0] <= point[0] < seen[0] + seen[2] and seen[1] <= point[1] < seen[1] + seen[3]:
                            node = top
                            for _ in range(40):
                                deeper = node.get_accessible_at_point(*point, SCREEN)
                                if deeper is None or deeper == node:
                                    break
                                node = hit = deeper
                            if hit is not None:
                                break
            if hit is not None:
                break
        # A tooltip and an open menu stand somewhere else than GTK 4's hit test of the window thinks.
        one = hit if kind == WINDOW and not over else None
        while one is not None and one.get_role_name() not in ('frame', 'application'):
            if one.get_role_name() in ('tool tip', 'menu', 'popup menu'):
                hit = None
                break
            one = one.get_parent()
        if hit is None:
            return {'part': None, 'names': [], 'roles': [], 'near': [], 'unsure': unsure}
        part, names, roles, one = None, [], [], hit
        for _ in range(8):
            role = one.get_role_name()
            if role in ('frame', 'window', 'application', 'dialog'):
                break
            name = called(one, role)
            roles.append(role)
            if name and (role in OPERABLE or (one == hit and role not in QUIET)) and role not in ('menu', 'list box'):
                names.append(name[:120])
            if part is None and role in OPERABLE and role not in ('menu', 'list box'):
                part, owner = told(one, [], kind), one
            one = one.get_parent()
            if one is None:
                break
        beside = near(owner) if part else []
        part = part or told(hit, [], kind)
        return {'part': {**part, 'name': part['name'][:120]}, 'names': names, 'roles': roles, 'near': beside, 'unsure': False, **page_of(hit)}
    if 'at' in asked:
        want, nodes, hits, whole = asked['at'], 0, [], True
        found = list(apps(name=want.get('app'), pid=want.get('pid')))
        end = time.monotonic() + want.get('seconds', 1.5)
        for app in found:
            stack, kind = [(app, [])], within(app)
            while stack and time.monotonic() < end and nodes < 6000:
                node, path = stack.pop()
                nodes += 1
                try:
                    role = node.get_role_name()
                    shown, _ = showing(node)
                    if not shown and role not in ('application', 'frame', 'window'):
                        continue
                    at = place(node, kind)
                    if role not in QUIET and at and at[0] <= want['x'] < at[0] + at[2] and at[1] <= want['y'] < at[1] + at[3]:
                        hits.append((at[2] * at[3], told(node, path, kind)))
                    stack.extend((c, [*path, i]) for i, c in children(node))
                except GLib.Error:
                    continue
            whole = whole and not stack
        return {'at': [part for _, part in sorted(hits, key=lambda h: h[0])[:12]], 'whole': whole}
    if 'focus' in asked:
        want, nodes, whole = asked['focus'], 0, True
        found = list(apps(name=want.get('app'), pid=want.get('pid')))
        end = time.monotonic() + want.get('seconds', 1.5)
        for app in found:
            kind = within(app)
            stack = [(app, [], None)]
            while stack and time.monotonic() < end and nodes < 4000:
                node, path, top = stack.pop()
                nodes += 1
                try:
                    states = node.get_state_set()
                    if states.contains(S.FOCUSED) and node.get_role_name() not in ('application', 'frame', 'window'):
                        part = told(node, path, kind, Where(top, None, None, None) if kind == WINDOW and top is not None else None)
                        if 'classes' in part:
                            part['url'] = page_url(node)
                        return {'part': part, 'frame': place(top, kind) if top is not None else None, 'title': name_of(top) if top is not None else '',
                                'relative': kind == WINDOW, 'buttons': buttons(node), 'whole': True}
                    stack.extend((c, [*path, i], c if node == app else top) for i, c in children(node))
                except GLib.Error:
                    continue
            whole = whole and not (stack and nodes < 4000)      # an endless tree (a sheet of a million cells) tells nothing; one cut short by the time may
        return {'part': None, 'whole': whole}
    wanted = asked['words']
    box, popups, menus = wanted.get('box'), wanted.get('popups') or [], bool(wanted.get('menus'))
    roots, titled, frame, toolkit, kind = [], [], None, '', SCREEN
    for app in apps(name=wanted.get('app'), pid=wanted.get('pid')):
        # Browsers and Electron programs tell a whole page, also what is not on the screen, and build that telling only when asked: not them.
        toolkit = (app.get_toolkit_name() or '').lower()
        if toolkit.startswith(('gtk', 'gail', 'qt', 'clutter')):
            kind = within(app)
            # One window: only the one of exactly this title. Another window of the same program may be one that must not be read.
            for i, k in children(app, 60):
                if wanted.get('pid') and (k.get_name() or '') == wanted.get('title'):
                    titled.append(k)
                if menus and kind == SCREEN:
                    # An open menu's items stand in the tree of its window, or in a window of their own, without a name.
                    if (titled and titled[-1] == k) or (k.get_role_name() in ('window', 'popup menu', 'menu') and not name_of(k) and showing(k)[0]):
                        roots.append((k, [i], Where(None)))
                elif not wanted.get('pid') or menus or (titled and titled[-1] == k):
                    roots.append((k, [i], Where(k if kind == WINDOW else None, None, None, place(k, kind) if wanted.get('pid') else None)))
    if len(titled) == 1:
        frame = place(titled[0], kind)
    elif wanted.get('pid') and not menus:
        roots = []              # two windows of one title: which one is not known
    end = time.monotonic() + 2.5
    lines, seen, nodes, chars, cut, stack = [], set(), 0, 0, False, list(reversed(roots))
    while stack:
        if time.monotonic() > end or nodes >= NODES or len(lines) >= LINES or chars >= CHARS:
            cut = True
            break
        node, path, root = stack.pop()
        nodes += 1
        try:
            role = node.get_role_name()
            shown, states = showing(node)
            if not shown and role not in ('application', 'frame', 'window'):
                continue
            inner = menu_of(node, kind, popups) or deeper(node, role, kind, root)
            if menus and kind == WINDOW and not (inner and inner.menu):
                stack.extend(reversed([(c, [*path, i], inner) for i, c in children(node)]))      # only what stands in a menu
                continue
            if menus and kind == SCREEN and role not in ITEMS:
                stack.extend(reversed([(c, [*path, i], inner) for i, c in children(node)]))
                continue
            at = place(node, kind)
            # A container's own place says nothing (GNOME Shell's window claims a corner, its panels no size): only what is said is placed.
            fits = not box or (at is not None and at[0] < box[0] + box[2] and at[1] < box[1] + box[3] and at[0] + at[2] > box[0] and at[1] + at[3] > box[1] and at[3] <= 2 * box[3] + 8 and at[2] <= box[2])
            edit, hidden, value = states.contains(S.EDITABLE) or role in ('entry', 'terminal'), role == 'password text', ''
            name = called(node, role)
            if not hidden and not edit and role in TEXTUAL:
                try:
                    text = node.get_text_iface()
                    if text:
                        value = ' '.join(Atspi.Text.get_text(text, 0, min(400, Atspi.Text.get_character_count(text))).replace('￼', ' ').split())
                except (GLib.Error, AttributeError, TypeError):
                    value = ''
            said = name if not value or value == name else f'{name}: {value}' if name else value
            pressed = keys(node, role)
            if role in ITEMS and not said:
                said = '(it tells no name' + (f'; its keys: {pressed})' if pressed else ')')
            if hidden or edit:
                said = (name + ' ' if name else '') + ('(password field, not read)' if hidden or secret(node, role) else '(field, its text is in the picture)')
            if said and role not in QUIET and fits:
                marks = [word for state, word in STATES if states.contains(getattr(S, state))]
                what = said[:240] + (f" [{', '.join(marks)}]" if marks else '')
                usable = role in OPERABLE and at is not None and (states.contains(S.SENSITIVE) or states.contains(S.ENABLED))
                # A button says its name, then its label says it again; a label and its text are one thing.
                echo = bool(lines) and ((lines[-1]['said'] == said[:240] and role not in ITEMS) or (lines[-1]['role'] in NAMED and lines[-1]['said'].startswith(said) and path[:len(lines[-1]['path'])] == lines[-1]['path'])) and role in ('label', 'text', 'toggle button', 'static', 'icon')
                # A list's item and the one thing in it say the same.
                echo = echo or (bool(lines) and name and (lines[-1]['role'], lines[-1]['name']) == (role, name[:120]) and path[:len(lines[-1]['path'])] == lines[-1]['path'])
                if (role, what, at) not in seen and not echo:
                    seen.add((role, what, at))
                    lines.append({'role': role, 'what': what, 'said': said[:240], 'name': name[:120], 'keys': pressed, 'path': path, 'usable': bool(usable), **(put(node, kind, root) if usable else {'box': at, 'point': None, 'root': None})})
                    chars += len(what) + 12
            if not hidden:
                stack.extend(reversed([(c, [*path, i], inner) for i, c in children(node)]))
        except GLib.Error:
            continue
    return {'lines': lines, 'cut': cut, 'nodes': nodes, 'frame': frame, 'toolkit': toolkit, 'relative': kind == WINDOW}


if __name__ == '__main__':
    try:
        print(json.dumps(main(json.loads(sys.argv[1]))))
    except Exception as failure:     # its answer is optional, or its absence is an answer
        print(json.dumps({'error': f'{type(failure).__name__}: {failure}'[:200]}))
