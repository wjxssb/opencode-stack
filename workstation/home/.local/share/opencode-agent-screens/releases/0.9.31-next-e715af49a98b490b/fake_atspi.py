"""A fake accessibility bus for tests: a registry and one application that calls itself gnome-shell, on a D-Bus daemon of the test's own.
   fake_atspi.py <bus address> <log file> <ready file>
Every method call the application receives is written to the log, one line each: `Interface.Method`. Its tree:
   application "gnome-shell"
     frame "相册"                       (Component, at 100,100 400x300)
       push button "Open"                 (Component, Action with key binding "<Control>o")
       label "Hello there"                (Text)
       password text ""                   (Text, EditableText)
       text ""  focused, editable         (Text, EditableText: insertion works)
It answers GetItems at /org/a11y/atspi/cache (an empty cache), so that a client that asks is seen asking, not broken."""
import ctypes
import sys

import gi
gi.require_version('Atspi', '2.0')
from gi.repository import Atspi, Gio, GLib       # noqa: E402

ctypes.CDLL(None).prctl(15, b'gnome-shell', 0, 0, 0)     # PR_SET_NAME: a11y.py finds the shell by its process name

XML = """<node>
<interface name="org.a11y.atspi.Accessible">
  <property name="Name" type="s" access="read"/><property name="Description" type="s" access="read"/>
  <property name="Parent" type="(so)" access="read"/><property name="ChildCount" type="i" access="read"/>
  <method name="GetChildAtIndex"><arg direction="in" type="i"/><arg direction="out" type="(so)"/></method>
  <method name="GetChildren"><arg direction="out" type="a(so)"/></method>
  <method name="GetRole"><arg direction="out" type="u"/></method>
  <method name="GetRoleName"><arg direction="out" type="s"/></method>
  <method name="GetState"><arg direction="out" type="au"/></method>
  <method name="GetAttributes"><arg direction="out" type="a{ss}"/></method>
  <method name="GetRelationSet"><arg direction="out" type="a(ua(so))"/></method>
  <method name="GetInterfaces"><arg direction="out" type="as"/></method>
</interface>
<interface name="org.a11y.atspi.Component">
  <method name="GetExtents"><arg direction="in" type="u"/><arg direction="out" type="(iiii)"/></method>
  <method name="GetAccessibleAtPoint"><arg direction="in" type="i"/><arg direction="in" type="i"/><arg direction="in" type="u"/><arg direction="out" type="(so)"/></method>
</interface>
<interface name="org.a11y.atspi.Text">
  <property name="CharacterCount" type="i" access="read"/><property name="CaretOffset" type="i" access="read"/>
  <method name="GetText"><arg direction="in" type="i"/><arg direction="in" type="i"/><arg direction="out" type="s"/></method>
  <method name="SetCaretOffset"><arg direction="in" type="i"/><arg direction="out" type="b"/></method>
  <method name="GetNSelections"><arg direction="out" type="i"/></method>
  <method name="GetSelection"><arg direction="in" type="i"/><arg direction="out" type="i"/><arg direction="out" type="i"/></method>
  <method name="GetRangeExtents"><arg direction="in" type="i"/><arg direction="in" type="i"/><arg direction="in" type="u"/><arg direction="out" type="i"/><arg direction="out" type="i"/><arg direction="out" type="i"/><arg direction="out" type="i"/></method>
</interface>
<interface name="org.a11y.atspi.EditableText">
  <method name="InsertText"><arg direction="in" type="i"/><arg direction="in" type="s"/><arg direction="in" type="i"/><arg direction="out" type="b"/></method>
  <method name="DeleteText"><arg direction="in" type="i"/><arg direction="in" type="i"/><arg direction="out" type="b"/></method>
</interface>
<interface name="org.a11y.atspi.Action">
  <property name="NActions" type="i" access="read"/>
  <method name="GetKeyBinding"><arg direction="in" type="i"/><arg direction="out" type="s"/></method>
</interface>
<interface name="org.a11y.atspi.Application">
  <property name="ToolkitName" type="s" access="read"/><property name="Version" type="s" access="read"/>
  <method name="GetApplicationBusAddress"><arg direction="out" type="s"/></method>
</interface>
<interface name="org.a11y.atspi.Collection">
  <method name="GetMatches"><arg direction="in" type="(aiia{ss}iaiiasib)"/><arg direction="in" type="u"/><arg direction="in" type="i"/><arg direction="in" type="b"/><arg direction="out" type="a(so)"/></method>
</interface>
<interface name="org.a11y.atspi.Document">
  <method name="GetAttributeValue"><arg direction="in" type="s"/><arg direction="out" type="s"/></method>
</interface>
<interface name="org.a11y.atspi.Hyperlink">
  <method name="GetURI"><arg direction="in" type="i"/><arg direction="out" type="s"/></method>
</interface>
<interface name="org.a11y.atspi.Cache">
  <method name="GetItems"><arg direction="out" type="a((so)(so)(so)iiassusau)"/></method>
</interface>
</node>"""
INFO = Gio.DBusNodeInfo.new_for_xml(XML)
ROOT, NULL, CACHE = '/org/a11y/atspi/accessible/root', '/org/a11y/atspi/null', '/org/a11y/atspi/cache'
S, R = Atspi.StateType, Atspi.Role


def states(*names):
    words = [0, 0]
    for n in names:
        i = int(getattr(S, n))
        words[i // 32] |= 1 << (i % 32)
    return words


SEEN = ('SHOWING', 'VISIBLE', 'SENSITIVE', 'ENABLED')
# path: (role, name, parent, children, states, interfaces, extents, text)
TREE = {
    ROOT: (R.APPLICATION, 'gnome-shell', None, ['/f'], [], ['Accessible', 'Application'], None, None),
    '/f': (R.FRAME, '相册', ROOT, ['/f/b', '/f/l', '/f/p', '/f/t'], SEEN, ['Accessible', 'Component', 'Collection', 'Document'], (100, 100, 400, 300), None),
    '/f/b': (R.PUSH_BUTTON, 'Open', '/f', [], SEEN, ['Accessible', 'Component', 'Action', 'Hyperlink'], (110, 110, 80, 30), None),
    '/f/l': (R.LABEL, 'Hello there', '/f', [], SEEN, ['Accessible', 'Component', 'Text'], (110, 150, 200, 20), 'Hello there'),
    '/f/p': (R.PASSWORD_TEXT, '', '/f', [], (*SEEN, 'EDITABLE'), ['Accessible', 'Component', 'Text', 'EditableText'], (110, 180, 200, 24), 'secret'),
    '/f/t': (R.TEXT, '', '/f', [], (*SEEN, 'EDITABLE', 'FOCUSED'), ['Accessible', 'Component', 'Text', 'EditableText'], (110, 210, 200, 24), ''),
}
TEXTS = {p: v[7] for p, v in TREE.items() if v[7] is not None}
CARET = {p: 0 for p in TEXTS}


def main(address, log_path, ready):
    log = open(log_path, 'a', buffering=1)
    flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    registry = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
    app = Gio.DBusConnection.new_for_address_sync(address, flags, None, None)
    me = app.get_unique_name()
    registry.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName', GLib.Variant('(su)', ('org.a11y.atspi.Registry', 4)), None, 0, -1, None)
    ref = lambda path: (me, path) if path else ('', NULL)        # noqa: E731

    def on_registry(conn, sender, path, iface, method, params, invocation):
        if method == 'GetChildAtIndex':
            invocation.return_value(GLib.Variant('((so))', (ref(ROOT) if params.unpack()[0] == 0 else ('', NULL),)))
        elif method == 'GetRole':
            invocation.return_value(GLib.Variant('(u)', (int(R.DESKTOP_FRAME),)))
        elif method == 'GetChildren':
            invocation.return_value(GLib.Variant('(a(so))', ([ref(ROOT)],)))
        else:
            invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownMethod', method)

    def registry_prop(conn, sender, path, iface, name):
        return {'ChildCount': GLib.Variant('i', 1), 'Name': GLib.Variant('s', 'main'), 'Description': GLib.Variant('s', ''), 'Parent': GLib.Variant('(so)', ('', NULL))}.get(name)

    def on_app(conn, sender, path, iface, method, params, invocation):
        if path == '/barrier':          # the test's last call: everything a client sent before it was received and is in the log
            log.write('BARRIER\n')
            invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownObject', path)
            return
        log.write(f"{iface.rsplit('.', 1)[-1]}.{method}\n")
        if path == CACHE:               # GNOME Shell's whole cache: answered empty, so that a client that asks is seen asking, not broken
            invocation.return_value(GLib.Variant('(a((so)(so)(so)iiassusau))', ([],)))
            return
        node = TREE.get(path)
        if node is None:
            invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownObject', path)
            return
        role, name, parent, kids, st, ifaces, ext, _ = node
        a = params.unpack()
        if method == 'GetApplicationBusAddress':
            invocation.return_value(GLib.Variant('(s)', ('',)))
        elif method == 'GetChildAtIndex':
            invocation.return_value(GLib.Variant('((so))', (ref(kids[a[0]]) if 0 <= a[0] < len(kids) else ('', NULL),)))
        elif method == 'GetChildren':
            invocation.return_value(GLib.Variant('(a(so))', ([ref(k) for k in kids],)))
        elif method == 'GetRole':
            invocation.return_value(GLib.Variant('(u)', (int(role),)))
        elif method == 'GetRoleName':
            invocation.return_value(GLib.Variant('(s)', (Atspi.role_get_name(role),)))
        elif method == 'GetState':
            invocation.return_value(GLib.Variant('(au)', (states(*st),)))
        elif method == 'GetAttributes':
            invocation.return_value(GLib.Variant('(a{ss})', ({},)))
        elif method == 'GetRelationSet':
            invocation.return_value(GLib.Variant('(a(ua(so)))', ([],)))
        elif method == 'GetInterfaces':
            invocation.return_value(GLib.Variant('(as)', ([f'org.a11y.atspi.{i}' for i in ifaces],)))
        elif method == 'GetExtents' and ext:
            invocation.return_value(GLib.Variant('((iiii))', (ext,)))
        elif method == 'GetAccessibleAtPoint' and ext:
            hit = next((k for k in kids if TREE[k][6] and TREE[k][6][0] <= a[0] < TREE[k][6][0] + TREE[k][6][2] and TREE[k][6][1] <= a[1] < TREE[k][6][1] + TREE[k][6][3]), None)
            invocation.return_value(GLib.Variant('((so))', (ref(hit),)))
        elif method == 'GetText' and path in TEXTS:
            invocation.return_value(GLib.Variant('(s)', (TEXTS[path][a[0]:a[1] if a[1] >= 0 else None],)))
        elif method == 'SetCaretOffset' and path in TEXTS:
            CARET[path] = a[0]
            invocation.return_value(GLib.Variant('(b)', (True,)))
        elif method == 'GetNSelections':
            invocation.return_value(GLib.Variant('(i)', (0,)))
        elif method == 'InsertText' and path in TEXTS:
            TEXTS[path] = TEXTS[path][:a[0]] + a[1] + TEXTS[path][a[0]:]
            invocation.return_value(GLib.Variant('(b)', (True,)))
        elif method == 'DeleteText' and path in TEXTS:
            TEXTS[path] = TEXTS[path][:a[0]] + TEXTS[path][a[1]:]
            invocation.return_value(GLib.Variant('(b)', (True,)))
        elif method == 'GetMatches':
            rule, sortby, count, traverse = a
            focused = int(S.FOCUSED)
            wanted = rule[0][focused // 32] >> (focused % 32) & 1
            hits = [p for p in TREE if p.startswith(path + '/') and 'FOCUSED' in TREE[p][4]] if wanted and rule[1] == int(Atspi.CollectionMatchType.ALL) else []
            invocation.return_value(GLib.Variant('(a(so))', ([ref(h) for h in hits][:count],)))
        elif method == 'GetAttributeValue':
            invocation.return_value(GLib.Variant('(s)', ('https://example.test/page' if a[0] == 'DocURL' else '',)))
        elif method == 'GetURI':
            invocation.return_value(GLib.Variant('(s)', ('https://example.test/open',)))
        elif method == 'GetRangeExtents' and path in TEXTS:
            invocation.return_value(GLib.Variant('(iiii)', (ext[0] + 7 * a[0], ext[1], 7 * (a[1] - a[0]), ext[3])))
        elif method == 'GetKeyBinding':
            invocation.return_value(GLib.Variant('(s)', ('<Control>o',)))
        else:
            invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownMethod', f'{iface}.{method}')

    def app_prop(conn, sender, path, iface, name):
        log.write(f'Properties.Get {iface.rsplit(".", 1)[-1]}.{name}\n')
        node = TREE.get(path)
        if node is None:
            return None
        role, label, parent, kids, *_ = node
        return {'Name': GLib.Variant('s', label), 'Description': GLib.Variant('s', ''), 'ChildCount': GLib.Variant('i', len(kids)),
                'Parent': GLib.Variant('(so)', ref(parent) if parent else ('org.a11y.atspi.Registry', ROOT)), 'ToolkitName': GLib.Variant('s', 'clutter'),
                'Version': GLib.Variant('s', '46.0'), 'CharacterCount': GLib.Variant('i', len(TEXTS.get(path, ''))), 'CaretOffset': GLib.Variant('i', CARET.get(path, 0)),
                'NActions': GLib.Variant('i', 1)}.get(name)

    for i in INFO.interfaces:
        registry.register_object(ROOT, i, on_registry, registry_prop, None)
        registry.register_object(CACHE, i, on_app, app_prop, None)       # the registry's cache too: every place a client may ask
        for path in [*TREE, '/barrier', CACHE]:
            app.register_object(path, i, on_app, app_prop, None)
    with open(ready, 'w') as f:
        f.write(me)
    GLib.MainLoop().run()


if __name__ == '__main__':
    main(*sys.argv[1:4])
