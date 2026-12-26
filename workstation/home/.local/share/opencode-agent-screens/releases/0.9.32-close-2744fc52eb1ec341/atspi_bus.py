"""AT-SPI over D-Bus, one object at a time: the part of libatspi that a11y.py and a11y_type.py use, without libatspi.

Why not libatspi: every libatspi client asks each application it touches for its whole accessibility cache (org.a11y.atspi.Cache.GetItems,
atspi-misc.c handle_get_bus_address, unconditional in 2.52; ATSPI_NO_CACHE does not stop it), and walking the desktop's children touches every
application. GNOME Shell answers GetItems by taking a reference to every object in its cache (cache-adaptor.c impl_GetItems, ref_accessible_hf);
one object already freed in that cache and the shell dies with SIGSEGV. On X11 the session then shows "something has gone wrong" and the user is
logged out with every application (2026-11-28 09:56:05, desktop_look target=windows; evidence in work/2026-11-28-desktop-shell-crash-0f0c4d).

So this asks only what it reads, by the object's path: an object that is gone answers an error, nothing walks the shell's cache. It never calls
GetItems or GetApplicationBusAddress (both also make the application send this process every event from then on), registers no event listener,
and never initialises libatspi (only its enums are used: role names and state numbers, which are local).

    Atspi = connect(timeout_ms)      # then Atspi.get_desktop(0), node.get_child_at_index(i), Atspi.Text.get_text(node, a, b), …
Every failure is a GLib.Error, as with libatspi."""
import contextlib
import os
import time

import gi
gi.require_version('Atspi', '2.0')
from gi.repository import Atspi as _Enums, Gio, GLib       # noqa: E402  (enums only: _Enums.init() is never called)

ACCESSIBLE, COMPONENT, TEXT, EDITABLE, ACTION, APPLICATION, COLLECTION, DOCUMENT, HYPERLINK = (
    f'org.a11y.atspi.{n}' for n in ('Accessible', 'Component', 'Text', 'EditableText', 'Action', 'Application', 'Collection', 'Document', 'Hyperlink'))
PROPERTIES, ROOT, NULL = 'org.freedesktop.DBus.Properties', '/org/a11y/atspi/accessible/root', '/org/a11y/atspi/null'
REGISTRY = 'org.a11y.atspi.Registry'
AHEAD = frozenset({'Get', 'GetChildAtIndex', 'GetRole', 'GetState', 'GetInterfaces', 'GetAttributes', 'GetExtents'})        # what is asked beforehand (Atspi.ahead)
FORBIDDEN = frozenset({'GetItems', 'GetApplicationBusAddress', 'RegisterEvent', 'RegisterKeystrokeListener'})       # see the docstring


def address():
    """The accessibility bus: AT_SPI_BUS_ADDRESS, else what the session bus's org.a11y.Bus says."""
    told = os.environ.get('AT_SPI_BUS_ADDRESS')
    if told:
        return told
    session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return session.call_sync('org.a11y.Bus', '/org/a11y/bus', 'org.a11y.Bus', 'GetAddress', None, GLib.VariantType('(s)'), Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]


class Rect:
    __slots__ = ('x', 'y', 'width', 'height')

    def __init__(self, x, y, width, height):
        self.x, self.y, self.width, self.height = x, y, width, height


class Range:
    __slots__ = ('start_offset', 'end_offset')

    def __init__(self, start, end):
        self.start_offset, self.end_offset = start, end


class StateSet:
    def __init__(self, words):
        self.words = list(words)

    @classmethod
    def new(cls, states):
        return cls(bits(states, 2))

    def contains(self, state):
        n = int(state)
        return n // 32 < len(self.words) and bool(self.words[n // 32] >> (n % 32) & 1)


def bits(values, words):
    out = [0] * words
    for v in values:
        n = int(v)
        if 0 <= n < 32 * words:
            out[n // 32] |= 1 << (n % 32)
    return out


def signed(word):
    return word - (1 << 32) if word >= 1 << 31 else word


class MatchRule:
    """As libatspi's, marshalled as _atspi_match_rule_marshal does: (aiia{ss}iaiiasib)."""

    def __init__(self, states, statematch, attributes, attributematch, roles, rolematch, interfaces, interfacematch, invert):
        self.value = ([signed(w) for w in (states.words if states is not None else [0, 0])[:2]], int(statematch), dict(attributes or {}), int(attributematch),
                      [signed(w) for w in bits(roles or [], 4)], int(rolematch), list(interfaces or []), int(interfacematch), bool(invert))

    @classmethod
    def new(cls, *args):
        return cls(*args)


class Hyperlink:
    def __init__(self, node):
        self.node = node

    def get_uri(self, i):
        return self.node._call(HYPERLINK, 'GetURI', GLib.Variant('(i)', (int(i),)), '(s)')[0]


class App:
    __slots__ = ('bus_name',)

    def __init__(self, bus_name):
        self.bus_name = bus_name


class Relation:
    def __init__(self, kind, targets):
        self.kind, self.targets = kind, targets

    def get_relation_type(self):
        return _Enums.RelationType(self.kind)

    def get_n_targets(self):
        return len(self.targets)

    def get_target(self, i):
        return self.targets[i] if 0 <= i < len(self.targets) else None


class Bus:
    known = None            # answers that were asked for ahead, while somebody walks through what they are about (Atspi.ahead)

    def __init__(self, timeout_ms=1000, where=None):
        self.timeout, self.pids, self.conn = int(timeout_ms), {}, None
        try:
            self.conn = Gio.DBusConnection.new_for_address_sync(where or address(), Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        except GLib.Error as failure:
            self.absent = str(failure)          # no accessibility bus: a desktop without programs, as libatspi has it (it tells nothing, it is no error)

    def call(self, dest, path, iface, method, args=None, reply=None):
        if method in FORBIDDEN:
            raise GLib.Error(f'atspi_bus never sends {method}')
        if self.conn is None:
            if dest == REGISTRY and path == ROOT and method == 'Get' and args is not None and args.unpack() == (ACCESSIBLE, 'ChildCount'):
                return (0,)
            raise GLib.Error(f'no accessibility bus: {self.absent}')
        if self.known and method in AHEAD:
            told = self.known.get((dest, path, method, args.unpack() if args is not None else None))
            if told is not None:
                return told
        got = self.conn.call_sync(dest, path, iface, method, args, GLib.VariantType(reply) if reply else None, Gio.DBusCallFlags.NO_AUTO_START, self.timeout, None)
        return got.unpack() if got is not None else ()

    def many(self, calls, seconds):
        """The answers to many calls ((dest, path, iface, method, args), …), all sent at once: in their order, None for each that failed or was not
        answered in `seconds`. One after the other each waits for the one before it to get there and back, and a page has ten thousand parts."""
        answers, left = [None] * len(calls), [len(calls)]
        if self.conn is None or not calls:
            return answers
        context, cancel = GLib.MainContext.new(), Gio.Cancellable.new()

        def came(conn, result, n):
            left[0] -= 1
            try:
                got = conn.call_finish(result)
                answers[n] = got.unpack() if got is not None else ()
            except GLib.Error:                      # it is gone, or was not answered in time
                pass
        context.push_thread_default()
        try:
            for n, (dest, path, iface, method, args) in enumerate(calls):
                if method in FORBIDDEN:
                    raise GLib.Error(f'atspi_bus never sends {method}')
                self.conn.call(dest, path, iface, method, args, None, Gio.DBusCallFlags.NO_AUTO_START, self.timeout, cancel, came, n)
            until, alarm = time.monotonic() + seconds, GLib.timeout_source_new(max(1, int(seconds * 1000)))
            alarm.set_callback(lambda *_: False)
            alarm.attach(context)
            while left[0] > 0 and time.monotonic() < until:
                context.iteration(True)
            alarm.destroy()
            cancel.cancel()
            while left[0] > 0 and context.iteration(True):      # those that were called off say so
                pass
        finally:
            context.pop_thread_default()
        return answers

    def prop(self, dest, path, iface, name):
        return self.call(dest, path, 'org.freedesktop.DBus.Properties', 'Get', GLib.Variant('(ss)', (iface, name)), '(v)')[0]

    def node(self, ref):
        dest, path = ref
        return None if not dest or path == NULL else Node(self, dest, path)

    def pid(self, dest):
        if dest not in self.pids:
            self.pids[dest] = self.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'GetConnectionUnixProcessID', GLib.Variant('(s)', (dest,)), '(u)')[0]
        return self.pids[dest]


def role_name(role):
    """What libatspi calls a role by its number; None for one it does not know."""
    try:
        return _Enums.role_get_name(_Enums.Role(role)) or ''
    except (ValueError, TypeError):
        return None


class Node:
    """One accessible object, by (bus name, path). Equal when both are."""
    __slots__ = ('bus', 'dest', 'path', '_role', '_ifaces')

    def __init__(self, bus, dest, path):
        self.bus, self.dest, self.path, self._role, self._ifaces = bus, dest, path, None, None

    def __eq__(self, other):
        return isinstance(other, Node) and (self.dest, self.path) == (other.dest, other.path)

    def __hash__(self):
        return hash((self.dest, self.path))

    def __repr__(self):
        return f'<Node {self.dest} {self.path}>'

    def _call(self, iface, method, args=None, reply=None):
        return self.bus.call(self.dest, self.path, iface, method, args, reply)

    def _prop(self, iface, name):
        return self.bus.prop(self.dest, self.path, iface, name)

    # ---- Accessible
    def get_child_count(self):
        return int(self._prop(ACCESSIBLE, 'ChildCount'))

    def get_child_at_index(self, i):
        return self.bus.node(self._call(ACCESSIBLE, 'GetChildAtIndex', GLib.Variant('(i)', (int(i),)), '((so))')[0])

    def get_parent(self):
        return self.bus.node(self._prop(ACCESSIBLE, 'Parent'))

    def get_role(self):
        if self._role is None:
            self._role = self._call(ACCESSIBLE, 'GetRole', None, '(u)')[0]
        return self._role

    def get_role_name(self):
        told = role_name(self.get_role())
        return self._call(ACCESSIBLE, 'GetRoleName', None, '(s)')[0] if told is None else told

    def get_name(self):
        return self._prop(ACCESSIBLE, 'Name')

    def get_description(self):
        return self._prop(ACCESSIBLE, 'Description')

    def get_state_set(self):
        return StateSet(self._call(ACCESSIBLE, 'GetState', None, '(au)')[0])

    def get_attributes(self):
        return dict(self._call(ACCESSIBLE, 'GetAttributes', None, '(a{ss})')[0])

    def get_relation_set(self):
        return [Relation(kind, [t for t in (self.bus.node(r) for r in refs) if t is not None]) for kind, refs in self._call(ACCESSIBLE, 'GetRelationSet', None, '(a(ua(so)))')[0]]

    def get_interfaces(self):
        if self._ifaces is None:
            self._ifaces = frozenset(self._call(ACCESSIBLE, 'GetInterfaces', None, '(as)')[0])
        return self._ifaces

    def get_process_id(self):
        return self.bus.pid(self.dest)

    # ---- Application (of the program this object belongs to)
    def get_toolkit_name(self):
        return self.bus.prop(self.dest, ROOT, APPLICATION, 'ToolkitName')

    def get_toolkit_version(self):
        return self.bus.prop(self.dest, ROOT, APPLICATION, 'Version')

    # ---- Component
    def get_extents(self, kind):
        return Rect(*self._call(COMPONENT, 'GetExtents', GLib.Variant('(u)', (int(kind),)), '((iiii))')[0])

    def get_accessible_at_point(self, x, y, kind):
        return self.bus.node(self._call(COMPONENT, 'GetAccessibleAtPoint', GLib.Variant('(iiu)', (int(x), int(y), int(kind))), '((so))')[0])

    # ---- interfaces, as libatspi hands them out: the object itself, or None
    def _iface(self, name):
        return self if name in self.get_interfaces() else None

    def get_component_iface(self):
        return self._iface(COMPONENT)

    def get_text_iface(self):
        return self._iface(TEXT)

    def get_editable_text_iface(self):
        return self._iface(EDITABLE)

    def get_action_iface(self):
        return self._iface(ACTION)

    def get_collection_iface(self):
        return self._iface(COLLECTION)

    def get_document_iface(self):
        return self._iface(DOCUMENT)

    def get_hyperlink(self):
        return Hyperlink(self) if HYPERLINK in self.get_interfaces() else None

    @property
    def app(self):
        return App(self.dest)

    # ---- Collection
    def get_matches(self, rule, sortby, count, traverse):
        got = self._call(COLLECTION, 'GetMatches', GLib.Variant('((aiia{ss}iaiiasib)uib)', (rule.value, int(sortby), int(count), bool(traverse))), '(a(so))')[0]
        return [n for n in (self.bus.node(r) for r in got) if n is not None]


class Text:
    @staticmethod
    def get_character_count(node):
        return int(node._prop(TEXT, 'CharacterCount'))

    @staticmethod
    def get_text(node, start, end):
        return node._call(TEXT, 'GetText', GLib.Variant('(ii)', (int(start), int(end))), '(s)')[0]

    @staticmethod
    def get_caret_offset(node):
        return int(node._prop(TEXT, 'CaretOffset'))

    @staticmethod
    def set_caret_offset(node, at):
        return node._call(TEXT, 'SetCaretOffset', GLib.Variant('(i)', (int(at),)), '(b)')[0]

    @staticmethod
    def get_range_extents(node, start, end, kind):
        return Rect(*node._call(TEXT, 'GetRangeExtents', GLib.Variant('(iiu)', (int(start), int(end), int(kind))), '(iiii)'))

    @staticmethod
    def get_n_selections(node):
        return node._call(TEXT, 'GetNSelections', None, '(i)')[0]

    @staticmethod
    def get_selection(node, n):
        return Range(*node._call(TEXT, 'GetSelection', GLib.Variant('(i)', (int(n),)), '(ii)'))


class EditableText:
    @staticmethod
    def insert_text(node, at, words, length):
        return node._call(EDITABLE, 'InsertText', GLib.Variant('(isi)', (int(at), words, int(length))), '(b)')[0]       # as libatspi: the caller's length

    @staticmethod
    def delete_text(node, start, end):
        return node._call(EDITABLE, 'DeleteText', GLib.Variant('(ii)', (int(start), int(end))), '(b)')[0]


class Document:
    @staticmethod
    def get_document_attribute_value(node, name):
        return node._call(DOCUMENT, 'GetAttributeValue', GLib.Variant('(s)', (name,)), '(s)')[0]


class Action:
    @staticmethod
    def get_n_actions(node):
        return int(node._prop(ACTION, 'NActions'))

    @staticmethod
    def get_key_binding(node, i):
        return node._call(ACTION, 'GetKeyBinding', GLib.Variant('(i)', (int(i),)), '(s)')[0]


class Atspi:
    """What a11y.py, a11y_type.py and agent-screens' card_about.py call `Atspi`."""
    StateType, CoordType, Role, RelationType = _Enums.StateType, _Enums.CoordType, _Enums.Role, _Enums.RelationType
    CollectionMatchType, CollectionSortOrder = _Enums.CollectionMatchType, _Enums.CollectionSortOrder
    Text, EditableText, Action, Document, StateSet, MatchRule = Text, EditableText, Action, Document, StateSet, MatchRule

    def __init__(self, bus):
        self.bus = bus

    def get_desktop(self, i=0):
        return Node(self.bus, REGISTRY, ROOT)

    # What many objects are asked at once (Bus.many): (interface, method, arguments, what is made of the answer)
    ASKED = {
        'name': (PROPERTIES, 'Get', GLib.Variant('(ss)', (ACCESSIBLE, 'Name')), lambda bus, got: got[0]),
        'parent': (PROPERTIES, 'Get', GLib.Variant('(ss)', (ACCESSIBLE, 'Parent')), lambda bus, got: bus.node(got[0])),
        'role': (ACCESSIBLE, 'GetRole', None, lambda bus, got: role_name(got[0])),
        'attributes': (ACCESSIBLE, 'GetAttributes', None, lambda bus, got: dict(got[0])),
        'state': (ACCESSIBLE, 'GetState', None, lambda bus, got: StateSet(got[0])),
        'text': (TEXT, 'GetText', GLib.Variant('(ii)', (0, -1)), lambda bus, got: got[0]),
    }

    def asked(self, nodes, what, seconds):
        """One question to many objects: their answers in order, None where there is none."""
        iface, method, args, made = self.ASKED[what]
        got = self.bus.many([(node.dest, node.path, iface, method, args) for node in nodes], seconds)
        return [None if answer is None else made(self.bus, answer) for answer in got]

    # What a walk through a page asks of each part it comes to
    FACTS = ((ACCESSIBLE, 'GetRole', None), (ACCESSIBLE, 'GetState', None), (ACCESSIBLE, 'GetInterfaces', None), (ACCESSIBLE, 'GetAttributes', None),
             (PROPERTIES, 'Get', GLib.Variant('(ss)', (ACCESSIBLE, 'Name'))), (COMPONENT, 'GetExtents', GLib.Variant('(u)', (int(_Enums.CoordType.WINDOW),))))
    AT_ONCE, WIDEST = 1200, 400     # questions sent together: the program goes on between them; children of one part that are gone into

    @contextlib.contextmanager
    def ahead(self, root, within, until):
        """While a walk goes through what lies under `root`, from part to part and asking the same few things of each: they are asked beforehand, of
        all parts of a level at once, and the walk is answered from that. One look at a page asked five thousand things, each when the one before it was
        there and back, a third of them twice: most of its time (2026-12-24). `within(extents)`: whether the walk goes into a part that lies there.
        What was not answered in time the walk asks itself, as ever; and nothing is remembered after it."""
        if self.bus.known is not None:              # a walk in a walk
            yield
            return
        known, level, met = {}, [(root.dest, root.path)], {(root.dest, root.path)}

        def ask(calls):
            for n in range(0, len(calls), self.AT_ONCE):
                left = until - time.monotonic()
                if left <= 0:
                    return
                for call, answer in zip(calls[n:n + self.AT_ONCE], self.bus.many(calls[n:n + self.AT_ONCE], left)):
                    if answer is not None:
                        yield call, answer
        while level and time.monotonic() < until:
            inner = []
            for (dest, path, *_), (parts,) in ask([(*one, ACCESSIBLE, 'GetChildren', None) for one in level]):
                known[dest, path, 'Get', (ACCESSIBLE, 'ChildCount')] = (len(parts),)
                for n, part in enumerate(parts[:self.WIDEST]):
                    known[dest, path, 'GetChildAtIndex', (n,)] = (part,)
                    if part[0] and part[1] != NULL and part not in met:
                        met.add(part)
                        inner.append(part)
            for (dest, path, _, method, args), answer in ask([(*part, *fact) for part in inner for fact in self.FACTS]):
                known[dest, path, method, args.unpack() if args is not None else None] = answer
            window = (int(_Enums.CoordType.WINDOW),)
            level = [part for part in inner if within(*known.get((*part, 'GetExtents', window), ((0, 0, 0, 0),)))]
        self.bus.known = known
        try:
            yield
        finally:
            self.bus.known = None

    def anew(self):
        """For the rest of a walk all is asked as it is now: who waits until something says otherwise is not told what it said before."""
        self.bus.known = None


def connect(timeout_ms=1000, where=None):
    return Atspi(Bus(timeout_ms, where))
