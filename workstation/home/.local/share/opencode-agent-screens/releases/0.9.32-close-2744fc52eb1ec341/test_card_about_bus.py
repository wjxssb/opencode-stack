"""card_about.Tree never asks a program for its whole accessibility cache (org.a11y.atspi.Cache.GetItems): GNOME Shell died of that on 2026-11-28.
On a D-Bus daemon of the test's own with fake_atspi.py; the user's buses are never touched (the environment is replaced)."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


@unittest.skipUnless(shutil.which('dbus-daemon'), 'no dbus-daemon')
class TreeOnFakeBus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='card-about-bus-'))
        conf = cls.tmp / 'bus.conf'
        conf.write_text(f"""<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:dir={cls.tmp}</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>""")
        cls.daemon = subprocess.Popen(['dbus-daemon', '--config-file', str(conf), '--nofork', '--print-address'], stdout=subprocess.PIPE, text=True, env={'PATH': '/usr/bin:/bin'})
        cls.address = cls.daemon.stdout.readline().strip()
        cls.saved = {k: os.environ.get(k) for k in ('AT_SPI_BUS_ADDRESS', 'DBUS_SESSION_BUS_ADDRESS')}
        os.environ['AT_SPI_BUS_ADDRESS'] = os.environ['DBUS_SESSION_BUS_ADDRESS'] = cls.address
        cls.log, ready = cls.tmp / 'calls.log', cls.tmp / 'ready'
        cls.fake = subprocess.Popen([sys.executable, '-I', '-B', str(HERE / 'fake_atspi.py'), cls.address, str(cls.log), str(ready)],
                                    env={'PATH': '/usr/bin:/bin', 'HOME': str(cls.tmp), 'LANG': 'C.UTF-8'})
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError('the fake accessibility bus did not start')
        cls.app = ready.read_text()

    @classmethod
    def tearDownClass(cls):
        for p in (cls.fake, cls.daemon):
            p.kill()
            p.wait()
        cls.daemon.stdout.close()
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def calls(self):
        me = self.log.read_text().count('BARRIER')
        subprocess.run(['gdbus', 'call', '--address', self.address, '--dest', self.app, '--object-path', '/barrier', '--method', 'org.a11y.atspi.Accessible.GetRole', '--timeout', '5'],
                       capture_output=True, env={'PATH': '/usr/bin:/bin'})
        for _ in range(100):
            lines = self.log.read_text().split('\n')
            if lines.count('BARRIER') > me:
                return [x for x in lines if x and x != 'BARRIER']
            time.sleep(0.05)
        raise AssertionError('the fake program did not answer the barrier')

    def test_frames_describe_focused_without_the_whole_cache(self):
        import card_about   # noqa: PLC0415
        tree = card_about.Tree()
        self.assertEqual(tree.frames({'pid': self.fake.pid + 1}), [])
        frames = tree.frames({'pid': self.fake.pid})
        self.assertEqual([tree.ident(f) for f in frames], [f'{self.app} /f'])
        frame = frames[0]
        button = tree.describe(frame.get_child_at_index(0), (0, 0))
        self.assertEqual((button['name'], button.get('link'), button.get('text')), ('Open', 'https://example.test/open', 'Open'))
        self.assertEqual(button['box'], [110, 110, 80, 30])
        secret = tree.describe(frame.get_child_at_index(2), (0, 0))
        self.assertTrue(secret['password'])
        self.assertNotIn('text', secret)
        focused = tree.focused(frame, (0, 0), time.monotonic() + 2)
        self.assertTrue(focused and focused.get('focused') and focused.get('editable'), focused)
        calls = self.calls()
        # Many at once: the answers in the order of the questions, none for what is gone, and nothing but the questions.
        hello, gone = frame.get_child_at_index(1), tree.A.bus.node((self.app, '/f/gone'))
        some, asked = [frame, gone, hello], tree.A.asked
        self.assertEqual((asked(some, 'name', 2), asked(some, 'role', 2)), (['相册', None, 'Hello there'], ['frame', None, 'label']))
        self.assertEqual((asked([hello, gone], 'parent', 2), asked([hello], 'text', 2), asked([], 'name', 2)), ([frame, None], ['Hello there'], []))
        self.assertIn('Collection.GetMatches', calls)
        self.assertNotIn('Cache.GetItems', calls)
        self.assertNotIn('Application.GetApplicationBusAddress', calls)

    def test_a_walk_is_answered_from_what_was_asked_ahead_and_told_the_same(self):
        """2026-12-24: one look at a page asked its browser five thousand things one after the other, a third of them twice."""
        import card_about   # noqa: PLC0415
        tree = card_about.Tree()
        frame, task = tree.frames({'pid': self.fake.pid})[0], {'size': [400, 300], 'words': True, 'seconds': 5}
        tree.frame, tree.page = lambda task: (frame, (-100, -100)), lambda *a: (None, {})
        asked, told = [], []
        for web in (False, True):
            before = len(self.calls())
            got = tree.elements({**task, 'web': web})
            told.append({key: got.get(key) for key in ('elements', 'words')})
            asked.append(self.calls()[before:])
        self.assertEqual(told[0], told[1])
        self.assertTrue([e for e in told[1]['elements'] if e.get('name') == 'Open'], told[1])
        # (five parts and the window they are in: nothing is asked twice, and no part for its parts one by one)
        many = [call for call in ('Accessible.GetRole', 'Accessible.GetState', 'Component.GetExtents', 'Accessible.GetAttributes') if asked[1].count(call) > 6]
        self.assertEqual((many, asked[0].count('Accessible.GetRole') > 6, 'Accessible.GetChildAtIndex' in asked[1]), ([], True, False))
        # It is over with the walk: what is asked afterwards is asked anew; and what a walk was not told beforehand it asks itself.
        bus, button = tree.A.bus, frame.get_child_at_index(0)
        self.assertIsNone(bus.known)
        with tree.A.ahead(frame, lambda extents: False, time.monotonic() + 2):
            self.assertEqual((button.get_name(), len(bus.known) > 20), ('Open', True))
            known = bus.known
            with tree.A.ahead(frame, lambda extents: True, time.monotonic() + 2):
                self.assertIs(bus.known, known)
            self.assertEqual(tree.A.Text.get_text(frame.get_child_at_index(1), 0, 5), 'Hello')
            self.assertEqual([tree.role(n)[0] for n in tree.everywhere(frame)], [])                       # (a question with lists in it)
            # Where a thing is that is about to be pressed is waited for: told what was asked ahead, it never came (2026-12-24, a list just turned).
            ways = iter([{'old': True}, {'old': True}, {'at': (1, 2)}])
            tree.reach = lambda frame, node, b, view: (seen.append((bus.known, b)), next(ways))[1]
            seen = []
            self.assertEqual(tree.reached(frame, button, (1, 1, 1, 1), None, time.monotonic() + 2), ((110, 110, 80, 30), {'at': (1, 2)}))
            self.assertEqual(seen, [(None, (110, 110, 80, 30))] * 3)
        with self.assertRaises(ZeroDivisionError), tree.A.ahead(frame, lambda extents: True, time.monotonic() - 1):
            self.assertEqual(frame.get_child_count(), 4)
            1 / 0
        self.assertIsNone(bus.known)


class SelectorBudget(unittest.TestCase):
    def test_missing_from_a_truncated_walk_is_not_absent(self):
        from types import SimpleNamespace
        from card_about import About
        from cards import Refused
        about = About.__new__(About)
        about.look = lambda *a, **k: {"accessible": True, "truncated": True, "elements": []}
        with self.assertRaises(Refused) as failure:
            about.spot(SimpleNamespace(kind="web", size=(80, 60)), "#name")
        self.assertEqual(failure.exception.code, "INCOMPLETE_VIEW")

    def test_what_was_cut_short_by_its_time_is_read_again_with_more(self):
        """2026-12-24, beside a model being loaded: a list that was open passed for shut, and a field for one that was not read to its end."""
        from types import SimpleNamespace
        from card_about import LONGEST, About
        about, card, asked = About.__new__(About), SimpleNamespace(pid=7), []
        about.mute = {}

        def reads(*answers):
            asked.clear()
            rest = iter(answers)
            about.look_once = lambda card, seconds, deadline, **task: asked.append((seconds, deadline, task["op"])) or dict(next(rest))
        half, whole = {"accessible": True, "truncated": True, "late": True, "elements": [1]}, {"accessible": True, "elements": [1, 2]}
        reads(half, whole)
        self.assertEqual(about.look(card, seconds=3.0, op="page"), whole)
        self.assertEqual(asked, [(3.0, None, "page"), (LONGEST, None, "page")])
        # Longer than anybody waits: what there is of it, said to be a part; and it says so of itself, not by its time.
        reads(half, half)
        self.assertEqual(about.look(card, seconds=3.0, op="page"), {"accessible": True, "truncated": True, "elements": [1]})
        # What is asked all the time for the picture's sake, or has its own end, is not.
        for said in ({"op": "at"}, {"op": "about"}, {"op": "page", "deadline": time.monotonic() + 1}):
            reads(half, whole)
            self.assertEqual((about.look(card, **said)["elements"], len(asked)), ([1], 1))
        # One that does not answer at all is waited for so long once.
        reads({"late": True}, {"late": True}, {"late": True})
        self.assertEqual((about.look(card, op="find"), len(asked)), ({}, 2))
        self.assertEqual((about.look(card, op="find"), len(asked)), ({}, 3))

    def test_the_helper_says_when_its_time_was_what_ended_it(self):
        code = ("import card_about, time\n"
                "class Tree:\n def __getattr__(self, name): return lambda task: time.sleep(task['takes']) or {'accessible': True}\n"
                "card_about.Tree = Tree\ncard_about.serve()\n")
        lines = "".join(json.dumps({"op": "page", "seconds": 0.2, "takes": takes, "id": n}) + "\n" for n, takes in enumerate((0, 0.3)))
        out = subprocess.run([sys.executable, "-B", "-c", code], input=lines.encode(), capture_output=True, timeout=20, cwd=os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual([json.loads(line).get("late", False) for line in out.stdout.splitlines()], [False, True], out.stderr.decode()[-400:])

    def test_one_state_snapshot_per_element_and_no_state_cached_across_lookups(self):
        from unittest.mock import MagicMock
        from card_about import Tree
        tree = Tree.__new__(Tree)
        tree.A = MagicMock()
        node = MagicMock()
        node.get_role_name.return_value = "entry"
        node.get_name.return_value = "Name"
        node.get_hyperlink.return_value = None
        tree.box = lambda _: (1, 1, 2, 2)
        tree.text = lambda *a: None
        node.get_state_set.return_value.contains.return_value = True
        self.assertTrue(tree.describe(node, (0, 0), path="a")["focused"])
        node.get_state_set.return_value.contains.return_value = False
        self.assertNotIn("focused", tree.describe(node, (0, 0), path="a"))
        self.assertEqual(node.get_state_set.call_count, 2)

    def test_a_field_says_what_it_shows_while_it_is_empty(self):
        from unittest.mock import MagicMock
        from card_about import Tree
        tree = Tree.__new__(Tree)
        tree.A, node = MagicMock(), MagicMock()
        node.get_role_name.return_value = "entry"
        node.get_name.return_value = "Name"
        node.get_hyperlink.return_value = None
        tree.box = lambda _: (1, 1, 2, 2)
        tree.text = lambda *a: None
        for word in ("placeholder", "placeholder-text"):   # Chrome's word for it, and that of GTK and Firefox
            node.get_attributes.return_value = {word: "Your name", "id": "who"}
            said = tree.describe(node, (0, 0), path="a")
            self.assertEqual((said["name"], said["placeholder"], said["id"]), ("Name", "Your name", "who"))

    def test_a_page_id_is_resolved_in_the_document_before_the_browser_toolbar(self):
        from types import SimpleNamespace as N
        from card_about import Tree
        doc, field, frame = N(), N(), N()
        doc.get_child_count = lambda: 1
        doc.get_child_at_index = lambda n: field
        field.get_child_count = lambda: 0
        tree = Tree.__new__(Tree)
        tree.ahead, tree.A = lambda *a: contextlib.nullcontext(), N(anew=lambda: None)
        tree.frame = lambda t: (frame, (0, 0))
        tree.page = lambda *a: (doc, {"viewport": [0, 0, 20, 20]})
        tree.role = lambda n: ("document web", "document") if n is doc else ("entry", "textbox")
        tree.box = lambda n: (0, 0, 18, 18)
        tree.describe = lambda n, *a, **kw: {"id": "name", "role": "textbox", "box": [1, 1, 5, 5]}
        result = tree.elements({"web": True, "target": "#name", "size": [20, 20]})
        self.assertEqual([r["selector"] for r in result["elements"]], ["#name"])

    def test_the_picture_on_a_button_is_the_button(self):
        """2026-12-24: a click by its place on a button of the files program was told as one on "img", and refused as changed."""
        from types import SimpleNamespace as N
        from card_about import Tree

        def asked(*said):
            """The things at a point, from the frame inwards; each is all there is in the one before it."""
            nodes = [N(said=(role, role), called=name) for role, name in said]
            for node, inner, outer in zip(nodes, [*nodes[1:], None], [None, *nodes[:-1]]):
                node.get_component_iface = lambda inner=inner: N(get_accessible_at_point=lambda x, y, kind: inner)
                node.get_parent = lambda outer=outer: outer
            tree = Tree.__new__(Tree)
            tree.A = N(CoordType=N(WINDOW=1))
            tree.frame = lambda task, point: (nodes[0], (0, 0))
            tree.role, tree.name = lambda n: n.said, lambda n: n.called
            tree.child_at = lambda *a: None
            tree.describe = lambda n, *a, **kw: {"role": n.said[1], "name": n.called, "box": [0, 0, 18, 18]}
            element = tree.at({"point": [9, 9]})["element"]
            return element["role"], element["name"]
        self.assertEqual(asked(("window", "文件"), ("button", "当前文件夹菜单"), ("group", ""), ("img", "")), ("button", "当前文件夹菜单"))
        self.assertEqual(asked(("window", "文件"), ("button", "打开"), ("img", "猫.png")), ("img", "猫.png"))
        self.assertEqual(asked(("window", "图像"), ("group", ""), ("img", "")), ("img", ""))

    def test_a_thing_two_parents_hold_is_in_the_list_once(self):
        """GTK 4 holds the page of a view switcher twice: one button was two of the same name for an agent (2026-12-24)."""
        from types import SimpleNamespace as N
        from card_about import Tree

        def made(n, role, name, children, dest=":1.0"):
            node = N(dest=dest, path=f"/a11y/{n}" if dest else None, said=(role, role), called=name)
            node.get_child_count = lambda: len(children)
            node.get_child_at_index = lambda i: children[i]
            return node
        button = made(3, "button", "添加闹钟", [])
        frame = made(0, "window", "", [made(1, "group", "", [button]), made(2, "group", "", [button]), made(4, "button", "添加闹钟", []),
                                       made(0, "button", "nobody's", [], dest=None), made(0, "button", "nobody's", [], dest=None)])
        tree = Tree.__new__(Tree)
        tree.frame = lambda t: (frame, (0, 0))
        tree.role = lambda n: n.said
        tree.box = lambda n: (0, 0, 18, 18)
        tree.describe = lambda n, *a, **kw: {"role": n.said[1], "name": n.called, "box": [0, 0, 18, 18]}
        found = tree.elements({"size": [20, 20]})["elements"]
        self.assertEqual([r["selector"] for r in found], ['role=button[name="添加闹钟"]', 'role=button[name="添加闹钟"] >> nth=1',
                                                          'role=button[name="nobody\'s"]', 'role=button[name="nobody\'s"] >> nth=1'])


ON = ("SHOWING", "VISIBLE", "ENABLED")


class Part:
    """A part of a window as the bus tells it. `at`: its place on the screen, where that is another than in its window."""
    made = 0

    def __init__(self, raw, name="", box=(0, 0, 0, 0), parts=(), states=ON, at=None, value=None, **attributes):
        Part.made += 1
        self.dest, self.path = ":1.7", f"/part/{Part.made}"
        self.raw, self.called, self.place, self.parts, self.states = raw, name, box, list(parts), states
        self.at, self.value, self.attributes, self.up = at or box, value, attributes, None
        for part in self.parts:
            part.up = self

    get_role_name = lambda self: self.raw
    get_name = lambda self: self.called
    get_parent = lambda self: self.up
    get_child_count = lambda self: len(self.parts)
    get_child_at_index = lambda self, i: self.parts[i]
    get_attributes = lambda self: self.attributes
    get_hyperlink = lambda self: None
    get_relation_set = lambda self: []
    get_text_iface = lambda self: self if self.attributes.get("letters") else None
    get_component_iface = lambda self: self
    get_state_set = lambda self: self

    def contains(self, state):
        return state in self.states

    def get_extents(self, kind):
        from types import SimpleNamespace as N
        return N(**dict(zip(("x", "y", "width", "height"), self.at if kind == "screen" else self.place)))

    def get_accessible_at_point(self, x, y, kind):
        """As a browser says it: what is on top there, all scrolling and covering counted."""
        def top(part):
            for inner in reversed(part.parts):
                found = top(inner)
                if found:
                    return found
            b = part.place
            return part if not part.attributes.get("through") and "SHOWING" in part.states and b[0] <= x < b[0] + b[2] and b[1] <= y < b[1] + min(b[3], part.attributes.get("cut", b[3])) else None
        return top(self)

    def _prop(self, interface, name):
        return self.value[("MinimumValue", "MaximumValue", "CurrentValue").index(name)]


def labelled(label):
    from types import SimpleNamespace as N
    return N(get_relation_type=lambda: "labelled by", get_n_targets=lambda: 1, get_target=lambda i: label)


def span(boxes):
    from types import SimpleNamespace as N
    left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
    return N(x=left, y=top, width=max(b[0] + b[2] for b in boxes) - left, height=max(b[1] + b[3] for b in boxes) - top)


def tree_of(frame, doc=None):
    from types import SimpleNamespace as N
    from card_about import Tree
    tree = Tree.__new__(Tree)
    names = (*ON, "SENSITIVE", "EDITABLE", "CHECKED", "SELECTED", "FOCUSED", "EXPANDED", "ACTIVE", "HAS_POPUP", "READ_ONLY", "MULTISELECTABLE")
    text = N(get_character_count=lambda node: len(node.attributes["letters"]), get_text=lambda node, start, end: node.called,
             get_range_extents=lambda node, start, end, kind: span(node.attributes["letters"][start:end]))
    tree.A = N(StateType=N(**{n: n for n in names}), CoordType=N(WINDOW="window", SCREEN="screen"), RelationType=N(LABELLED_BY="labelled by"), Text=text)
    tree.frame = lambda task, point=None: (frame, (0, 0))
    tells = {"name": lambda n: n.called, "parent": lambda n: n.up, "role": lambda n: n.raw, "attributes": lambda n: n.attributes, "state": lambda n: n,
             "text": lambda n: n.attributes.get("holds", "")}
    tree.A.asked = lambda nodes, what, seconds: [tells[what](node) for node in nodes]
    tree.A.ahead, tree.A.anew = lambda root, within, until: contextlib.nullcontext(), lambda: None
    if doc is not None:
        tree.page = lambda *a: (doc, {"viewport": list(doc.place)})
    return tree


class WhatShows(unittest.TestCase):
    """2026-12-24: a press on "联系人8", scrolled out of its list, went to "删除全部" below the list and was told as done."""

    def page(self):
        people = [Part("push button", f"联系人{n}", (10, 10 + 40 * n, 200, 36), states=ON if n < 3 else ("VISIBLE", "ENABLED"),
                       **({"cut": 6} if n == 2 else {})) for n in range(6)]
        below = Part("push button", "删除全部", (10, 160, 200, 40))
        under, over = Part("push button", "盖住的", (300, 20, 80, 30)), Part("section", "上面一层", (280, 0, 150, 90))
        nameless, veil = Part("push button", "也盖住", (300, 100, 80, 30)), Part("section", "", (280, 95, 150, 40))
        # The picture on a button lets a press through to it; an empty part of a list is not the thing that should be there.
        icon = Part("image", "放大镜", (464, 24, 16, 16), through=True)
        search = Part("push button", "", (460, 20, 24, 24), [icon])
        lost = Part("image", "角标", (464, 64, 16, 16), through=True)
        tick = Part("check box", "同意", (300, 200, 16, 16))
        label = Part("label", "", (296, 196, 120, 24), [Part("section", "", (298, 198, 20, 20))])
        tick.get_relation_set = lambda: [labelled(label)]
        doc = Part("document web", "页面", (0, 0, 600, 400), [Part("section", "", (0, 0, 220, 100), people), below, under, over, nameless, veil, search,
                                                             Part("section", "", (450, 60, 60, 30), [lost]), tick, label])
        return tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)

    def ask(self, tree, target=None, web=True):
        return tree.elements({"web": web, "size": [600, 400], **({"target": target} if target else {})})

    def test_what_is_scrolled_away_inside_a_page_is_not_listed_and_never_pressed(self):
        tree = self.page()
        names = [e["name"] for e in self.ask(tree)["elements"] if e["role"] == "button"]
        self.assertEqual(names, ["联系人0", "联系人1", "联系人2", "删除全部", "盖住的", "也盖住", ""])
        gone = self.ask(tree, 'role=button[name="联系人4"]')
        self.assertTrue(gone["hidden"])
        self.assertEqual([e for e in gone["elements"] if e["name"] == "联系人4"], [])
        self.assertEqual(self.refused(gone, 'role=button[name="联系人4"]'), "SCROLLED_AWAY")

    def test_a_press_goes_where_the_thing_shows_or_nowhere(self):
        tree = self.page()
        self.assertEqual(self.ask(tree, 'role=button[name="联系人1"]')["spot"], [110, 68])                 # its middle
        self.assertLess(self.ask(tree, 'role=button[name="联系人2"]')["spot"][1], 96)                      # the strip of it that shows
        covered = self.ask(tree, 'role=button[name="盖住的"]')
        self.assertEqual((covered.get("spot"), covered["over"]), (None, "上面一层"))
        self.assertEqual(self.refused(covered, 'role=button[name="盖住的"]'), "COVERED")
        self.assertEqual(self.ask(tree, 'role=button[name="也盖住"]')["over"], "")                          # and not the name of the window
        self.assertEqual(self.ask(tree, 'role=img[name="放大镜"]')["spot"], [472, 32])                      # its button gets it
        self.assertFalse({"spot", "over"} & set(self.ask(tree, 'role=img[name="角标"]')))                   # not known: its middle, as ever
        self.assertEqual(self.ask(tree, 'role=checkbox[name="同意"]')["spot"], [308, 208])                 # its label draws it, and passes it on

    def test_what_has_no_selector_is_found_again_by_its_path(self):
        """A label that opens "choose a file" has neither an id nor a name of its own: it is written there (2026-12-24)."""
        words = Part("static", "选择照片", (34, 36, 62, 24))
        label = Part("label", "", (20, 30, 90, 40), [words])
        doc = Part("document web", "页面", (0, 0, 600, 400), [Part("section", "", (10, 20, 300, 60), [label])])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        found = next(e for e in self.ask(tree)["elements"] if e["text"] == "选择照片")
        self.assertEqual(self.ask(tree, found["atspi_path"])["spot"], [65, 48])
        label.place, words.place = (20, 40, 90, 40), (34, 46, 62, 24)      # the page moved on: pressed where it is now
        label.at, words.at = label.place, words.place
        self.assertEqual(self.ask(tree, found["atspi_path"])["spot"], [65, 58])
        self.assertEqual(self.refused(self.ask(tree, ":1.7:/part/0"), ":1.7:/part/0"), "NO_ELEMENT")

    def test_a_question_of_the_page_in_front_of_it_can_be_answered(self):
        """2026-12-24: confirm("删除？") takes the place of the whole page for the bus; its buttons were listed, and pressing one was refused as
        "this window cannot say what is in it"."""
        ask = Part("dialog", "probe.example 显示", (200, 100, 300, 120), [Part("static", "确定删除草稿？", (220, 120, 200, 20)),
                                                                       Part("push button", "取消", (300, 180, 60, 30)), Part("push button", "确定", (400, 180, 60, 30))])
        tree = tree_of(Part("frame", "probe.example 显示", (0, 0, 600, 400), [ask]))
        tree.page = lambda *a: (None, None)
        told = self.ask(tree)
        self.assertTrue(told["accessible"])
        self.assertEqual([e["name"] for e in told["elements"] if e["role"] == "button"], ["取消", "确定"])
        self.assertEqual([e["box"] for e in self.ask(tree, 'role=button[name="确定"]')["elements"]], [[400, 180, 60, 30]])
        # A window that says nothing of its page, and asks nothing, is as silent as ever.
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [Part("panel", "", (0, 0, 600, 80), [Part("push button", "返回", (0, 0, 30, 30))])]))
        tree.page = lambda *a: (None, None)
        self.assertFalse(self.ask(tree)["accessible"])

    def test_a_box_to_tick_that_its_label_draws_is_in_the_list_and_pressed_on_the_label(self):
        """A switch, a tick in the colours of the page: the input itself has no size, and says that it does not show."""
        gone = ("VISIBLE", "ENABLED")
        inside = Part("check box", "记住我", (14, 14, 76, 16), states=(*gone, "CHECKED"))
        beside, label = Part("check box", "订阅", (10, 60, 590, 340), states=gone), Part("label", "", (200, 60, 90, 24))
        beside.get_relation_set = lambda: [labelled(label)]
        folded = Part("check box", "收起来的", (10, 100, 80, 16), states=gone)
        doc = Part("document web", "页面", (0, 0, 600, 400), [Part("label", "", (10, 10, 80, 24), [inside, Part("static", "记住我", (34, 12, 50, 18))]), beside, label,
                                                             Part("label", "", (10, 100, 80, 16), [folded], states=gone)])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        ticks = [(e["name"], e["box"], bool(e.get("checked"))) for e in self.ask(tree)["elements"] if e["role"] == "checkbox"]
        self.assertEqual(ticks, [("记住我", [10, 10, 80, 24], True), ("订阅", [200, 60, 90, 24], False)])
        self.assertEqual(self.ask(tree, 'role=checkbox[name="记住我"]')["spot"], [50, 22])
        self.assertEqual(self.ask(tree, 'role=checkbox[name="订阅"]')["spot"], [245, 72])
        self.assertTrue(self.ask(tree, 'role=checkbox[name="收起来的"]')["hidden"])

    def test_a_link_that_runs_on_in_the_next_line_is_pressed_on_its_letters(self):
        letters = [(273, 48, 16, 18), (288, 48, 16, 18), (14, 71, 15, 17), (29, 71, 15, 17)]     # counted from the page, not from the window
        doc = Part("document web", "页面", (0, 88, 600, 312), [Part("link", "断开的链", (18, 136, 290, 40), letters=letters),
                                                              Part("link", "一整块", (18, 200, 290, 64), letters=letters)])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        self.assertEqual(self.ask(tree, 'role=link[name="断开的链"]')["spot"], [285, 145])
        self.assertEqual(self.ask(tree, 'role=link[name="一整块"]')["spot"], [163, 232])

    def test_an_id_that_is_there_twice_tells_the_two_apart_and_a_thing_with_an_id_is_found_by_its_name_too(self):
        """A frame in the page had a button of the same id: "别站按钮" pressed "同站按钮" (2026-12-24)."""
        doc = Part("document web", "页面", (0, 0, 600, 400), [Part("push button", "同站按钮", (10, 10, 80, 30), id="b"), Part("push button", "别站按钮", (210, 10, 80, 30), id="b"),
                                                             Part("push button", "别站按钮", (410, 10, 80, 30), id="c")])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        self.assertEqual([e["selector"] for e in self.ask(tree)["elements"] if e["role"] == "button"], ["#b", "#b >> nth=1", "#c"])
        for selector, left in (("#b", 50), ("#b >> nth=1", 250), ("#c", 450), ('role=button[name="同站按钮"]', 50), ('role=button[name="别站按钮"]', 250),
                               ('role=button[name="别站按钮"] >> nth=1', 450)):
            found = self.ask(tree, selector)
            self.assertEqual((found["spot"], found["elements"][0]["selector"]), ([left, 25], selector))
        self.assertNotIn("spot", self.ask(tree, "#b >> nth=2"))

    def refused(self, found, selector):
        from types import SimpleNamespace as N
        from card_about import About
        from cards import Refused
        about = About.__new__(About)
        about.look = lambda *a, **k: {**found, "accessible": True}
        with self.assertRaises(Refused) as failure:
            about.spot(N(kind="web", size=(600, 400)), selector)
        return failure.exception.code


class Fields(unittest.TestCase):
    def lists(self, shut):
        """A choice field of a page: shut, all its entries lie on it; open, those in view say so."""
        states = [("ENABLED", *(("SHOWING", "SELECTED") if n == 0 else ())) if shut else ("ENABLED", *(("SHOWING",) if n < 3 else ())) for n in range(5)]
        entries = [Part("menu item", name, (20, 20, 100, 10) if shut else (20, 40 + 20 * n, 100, 20), states=states[n] if name != "三班" else states[n][1:])
                   for n, name in enumerate(("请选择", "一班", "二班", "三班", "四班"))]
        menu = Part("menu", "", (20, 20, 100, 10), [entries[0], Part("section", "", (0, 0, 0, 0), entries[1:], states=())], states=("ENABLED",) if shut else ON)
        field = Part("combo box", "班级", (20, 20, 100, 30), [menu], states=(*ON, *(() if shut else ("EXPANDED",))))
        after = Part("push button", "提交", (20, 300, 80, 30), states=("SHOWING", "VISIBLE"))
        doc = Part("document web", "页面", (0, 0, 600, 400), [field, after])
        return tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)

    def rows(self, tree, *keys):
        return [tuple(e.get(k) for k in ("role", "name", *keys)) for e in tree.elements({"web": True, "size": [600, 400]})["elements"]
                if e["role"] != "document" and e["role"] != "window"]

    ask = WhatShows.ask

    def test_a_shut_list_is_one_line_with_what_it_offers(self):
        self.assertEqual(self.rows(self.lists(True), "text", "choices", "disabled"), [
            ("combobox", "班级", "请选择", ["请选择", "一班", "二班", "四班"], None), ("button", "提交", "提交", None, True)])

    def test_an_open_one_has_its_entries_that_show(self):
        self.assertEqual(self.rows(self.lists(False), "choice", "box"), [
            ("combobox", "班级", None, [20, 20, 100, 30]), ("menuitem", "请选择", True, [20, 40, 100, 20]), ("menuitem", "一班", True, [20, 60, 100, 20]),
            ("menuitem", "二班", True, [20, 80, 100, 20]), ("button", "提交", None, [20, 300, 80, 30])])

    def test_a_date_is_told_whole_and_a_slider_where_it_stands(self):
        def date(*held):
            def part(name, x, most, value):
                return Part("spin button", f"{name} 日期", (x, 12, 20, 16), value=(1, most, int(value or 0)),
                            **({"valuetext": value} if value else {"valuetext": "0"}), placeholder=name)
            parts = [part("年", 12, 275760, held[0]), Part("static", "/", (33, 12, 4, 16)), part("月", 40, 12, held[1]), Part("static", "/", (61, 12, 4, 16)),
                     part("日", 68, 31, held[2])]
            doc = Part("document web", "页面", (0, 0, 600, 400), [
                Part("date editor", "日期", (10, 10, 100, 20), [Part("section", "", (10, 10, 90, 20), parts), Part("push button", "日历", (92, 12, 16, 16))]),
                Part("section", "", (10, 40, 200, 20), [Part("static", "时间", (10, 40, 30, 16))]),
                Part("slider", "音量", (10, 80, 100, 20), value=(0, 100, 40)), Part("push button", "远", (10, 120, 60, 20))])
            tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
            words = [w["text"] for w in tree.elements({"web": True, "size": [600, 400], "words": True})["words"]]
            return self.rows(tree, "text", "placeholder", "range"), " ".join(words[:5])
        said, written = date("", "", "")
        self.assertEqual((said[0], written), (("dateeditor", "日期", None, "年/月/日", None), "年 / 月 / 日"))
        said, written = date("2026", "12", "")
        self.assertEqual(written, "2026 / 12 / 日")
        self.assertEqual(said[0], ("dateeditor", "日期", "2026/12/日", None, None))
        self.assertIn(("spinbutton", "月 日期", "12", "月", [1, 12]), said)
        self.assertIn(("spinbutton", "日 日期", None, "日", [1, 31]), said)
        self.assertIn(("slider", "音量", "40", None, [0, 100]), said)

    def test_what_a_press_opens_is_told_and_a_field_that_is_only_read_can_be_pressed(self):
        """2026-12-24: typed at, four of four lists that a page had drawn itself were told as filled in, with nothing chosen."""
        opens = (*ON, "HAS_POPUP")
        entry = Part("list item", "甲", (10, 170, 100, 20))
        doc = Part("document web", "页面", (0, 0, 600, 400), [
            Part("push button", "职业", (10, 10, 100, 30), states=opens, haspopup="listbox"), Part("push button", "更多", (10, 50, 100, 30), states=opens, haspopup="menu"),
            Part("push button", "帮助", (10, 90, 100, 30), states=opens, haspopup="dialog"),
            Part("combo box", "省份", (150, 10, 100, 30), states=("SHOWING", "VISIBLE", "READ_ONLY", "HAS_POPUP"), haspopup="listbox"),
            Part("push button", "停用", (150, 50, 100, 30), states=("SHOWING", "VISIBLE")),
            Part("list box", "课程", (10, 170, 100, 60), [entry], states=(*ON, "MULTISELECTABLE"), id="many")])
        self.assertEqual(self.rows(tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc), "opens", "several", "disabled", "id"), [
            ("button", "职业", "list", None, None, None), ("button", "更多", "menu", None, None, None), ("button", "帮助", "dialog", None, None, None),
            ("combobox", "省份", "list", None, None, None), ("button", "停用", None, None, True, None),
            ("listbox", "课程", None, True, None, "many"), ("listitem", "甲", None, None, None, None)])

    def test_a_list_that_nobody_sees_is_not_told_beside_the_one_that_shows(self):
        """2026-12-24, Ant Design: a list of no size holds the first entries once more, for whoever has the page read to them."""
        def page(seen):
            twin = Part("list box", "", (10, 60, 0, 0), [Part("list item", name, (10, 60 + 90 * n, 14, 90), through=not seen) for n, name in enumerate(("北京", "天津"))])
            shows = [Part("static", name, (24, 66 + 30 * n, 60, 18)) for n, name in enumerate(("北京", "天津", "河北"))]
            doc = Part("document web", "页面", (0, 0, 600, 400), [Part("section", "", (10, 60, 200, 200), shows), twin])
            return [row[:2] for row in self.rows(tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc))]
        self.assertEqual(page(False), [("text", "北京"), ("text", "天津"), ("text", "河北")])
        self.assertIn(("listitem", "北京"), page(True))               # of no size itself, and what is in it shows all the same

    def test_a_slider_goes_to_a_number_at_once_or_by_its_own_steps(self):
        class Slider(Part):
            """One of the browser's own takes a number; one that the page drew itself goes by steps, the arrow keys; many take neither."""
            def __init__(self, takes, step=0):
                super().__init__("slider", "亮度", (10, 10, 100, 20), value=[0, 100, 50])
                self.takes, self.step, self.did = takes, step, []

            def _prop(self, interface, name):
                return 2 if name == "NActions" else super()._prop(interface, name)

            def _call(self, interface, method, args, kind):
                if method == "GetName":
                    return ("increment" if args.unpack()[0] else "decrement",)
                self.did.append(method)
                if method == "Set" and self.takes:
                    self.value[2] = round(args.unpack()[2] / 5) * 5
                if method == "DoAction":
                    self.value[2] = min(100, max(0, self.value[2] + (self.step if args.unpack()[0] else -self.step)))
                return (True,)

        for slider, wanted, holds, steps in ((Slider(True), 80, 80, 0), (Slider(True), 63, 65, 0), (Slider(False, 1), 65, 65, 15), (Slider(False, 5), 20, 20, 6),
                                             (Slider(False, 10), 74, 70, None), (Slider(False), 65, 50, 1), (Slider(True), 50, 50, 0)):
            doc = Part("document web", "页面", (0, 0, 600, 400), [slider])
            tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
            tree.at_path = lambda path, slider=slider: slider
            told = tree.choose({"web": True, "path": "x", "name": str(wanted)})
            self.assertEqual((told["chosen"], told["element"]["text"]), (holds != 50 or wanted == 50, str(holds)), (wanted, slider.did))
            if steps is not None:
                self.assertEqual(slider.did.count("DoAction"), steps, wanted)

        class Busy(Slider):
            """One of a page on a busy computer: a step shows only now and then, one after the other."""
            waiting, looks = (), 0

            def _prop(self, interface, name):
                if name == "CurrentValue":
                    self.looks += 1
                    if self.waiting and not self.looks % 5:
                        self.value[2] += self.waiting[0]
                        self.waiting = self.waiting[1:]
                return super()._prop(interface, name)

            def _call(self, interface, method, args, kind):
                if method != "DoAction":
                    return super()._call(interface, method, args, kind)
                self.did.append(method)
                self.waiting = (*self.waiting, self.step if args.unpack()[0] else -self.step)
                return (True,)

        slider = Busy(False, 1)
        doc = Part("document web", "页面", (0, 0, 600, 400), [slider])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        tree.at_path = lambda path: slider
        told = tree.choose({"web": True, "path": "x", "name": "56", "seconds": 8})
        self.assertEqual((told["element"]["text"], slider.did.count("DoAction"), slider.waiting), ("56", 6, ()))

    def test_a_field_somebody_just_typed_in_is_made_to_say_what_it_holds(self):
        """2026-12-24: "12" typed over "1" in a number field of Chrome read "1", three times of four, until its caret moved."""
        from types import SimpleNamespace as N
        held = {"told": "1", "holds": "12", "caret": 2, "moves": 0}

        def move(node, at):
            held.update(caret=at, told=held["holds"], moves=held["moves"] + 1)
        tree = tree_of(None)
        tree.A.Text = N(get_caret_offset=lambda node: held["caret"], set_caret_offset=move, get_character_count=lambda node: len(held["told"]))
        tree.text = lambda node, raw, left=None: held["told"]
        self.assertEqual((tree.renewed(None, "entry", "1"), held["caret"], held["moves"]), ("12", 2, 2))
        self.assertEqual((tree.renewed(None, "entry", "12"), held["moves"]), ("12", 2))       # it says what it holds: its caret is left alone

    def test_a_letter_of_several_lines_is_read_whole_and_only_the_field_is_a_field(self):
        """2026-12-24: of two lines in a reply the page's text has the second as a part of its own; the first was told as all there was, and an
        editor made of paragraphs as empty, with "what was typed is not there"."""
        can, first = (*ON, "EDITABLE"), "第一行"
        line = lambda words, y, raw="section": Part(raw, words, (10, y, 300, 20), [Part("static", words, (10, y, 90, 20), states=can, letters=[(10, y, 9, 20)] * len(words))],  # noqa: E731
                                                    states=can, letters=[(10, y, 9, 20)] * len(words))
        mail = Part("entry", first + "\ufffc", (10, 10, 300, 80), [Part("static", first, (10, 10, 90, 20), states=can, letters=[(10, 10, 9, 20)] * 3), line("第二行", 30)],
                    states=can, letters=[(10, 10, 9, 20)] * 4)
        prose = Part("entry", "\ufffc\ufffc", (10, 100, 300, 80), [line("开头。", 100, "paragraph"), line("后来。", 120, "paragraph")], states=can, letters=[(10, 100, 9, 20)] * 2)
        one = Part("entry", "一行", (10, 200, 300, 20), states=can, letters=[(10, 200, 9, 20)] * 2)
        doc = Part("document web", "页面", (0, 0, 600, 400), [mail, prose, one])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [doc]), doc)
        told = self.ask(tree)["elements"]
        self.assertEqual([e["text"] for e in told if e["role"] == "textbox"], ["第一行 第二行", "开头。 后来。", "一行"])
        self.assertEqual([e["role"] for e in told if e.get("editable")], ["textbox"] * 3)
        tree.letters = lambda node, iface, n, off, box, inside, moved: lambda a, z: (10 + 9 * a, box[1], 9 * (z - a), 20)
        words = tree.spell(doc.up, (0, 0), doc, (600, 400), time.monotonic() + 5)["words"]
        self.assertEqual([w["text"] for w in words], ["第一行", "第二行", "开头。", "后来。", "一行"])

    def test_a_programs_button_without_a_name_is_called_by_what_stands_in_it(self):
        """The folders of a file dialog were nine buttons without a name."""
        folder = lambda name, x: Part("push button", "", (x, 10, 60, 30), [Part("filler", "", (x, 10, 60, 30), [Part("label", name, (x + 5, 14, 50, 20))])])  # noqa: E731
        icon = Part("push button", "", (200, 10, 30, 30), [Part("image", "", (205, 14, 16, 16))])
        tree = tree_of(Part("frame", "打开文件", (0, 0, 600, 400), [folder("home", 10), folder("work", 80), icon]))
        told = [e for e in self.ask(tree, web=False)["elements"] if e["role"] == "button"]
        self.assertEqual([(e.get("name"), e.get("selector")) for e in told], [("home", 'role=button[name="home"]'), ("work", 'role=button[name="work"]'), ("", None)])
        self.assertEqual(self.ask(tree, 'role=button[name="work"]', web=False)["elements"][0]["box"], [80, 10, 60, 30])

    def test_a_browsers_tabs_are_found_by_the_titles_of_their_pages(self):
        """All of them say the same id, and how much memory each takes behind its title."""
        strip = Part("page tab list", "", (0, 0, 600, 40), [Part("page tab", f"{name} - 内存用量 - {n}.6 MB", (10 + 200 * n, 0, 190, 40), id="view_20") for n, name in enumerate(("工作台", "通知 - 全文"))])
        inner = Part("page tab", "明细 - 本月 - 3 MB", (10, 60, 80, 30), id="detail")
        doc = Part("document web", "页面", (0, 50, 600, 350), [inner])
        tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [strip, doc]), doc)
        told = [(e["name"], e["selector"]) for e in self.ask(tree)["elements"] if e["role"] == "tab"]
        self.assertEqual(told, [("工作台", 'role=tab[name="工作台"]'), ("通知 - 全文", 'role=tab[name="通知 - 全文"]'), ("明细 - 本月 - 3 MB", "#detail")])
        found = self.ask(tree, 'role=tab[name="通知 - 全文"]')
        self.assertEqual(found["elements"][0]["box"], [210, 0, 190, 40])
        # It is pressed where it lies: above the page, whose edges cut off only what is in the page.
        from types import SimpleNamespace as N
        from card_about import About
        about, card = About.__new__(About), N(kind="web", size=(600, 400))
        about.look = lambda *a, **k: {**found, "accessible": True, "page": {"viewport": [0, 50, 600, 350]}}
        self.assertEqual(about.spot(card, 'role=tab[name="通知 - 全文"]'), ((305.0, 20.0), False))

    def test_the_entries_of_a_programs_menu_are_where_the_menu_is(self):
        """GTK 3 counts them from the menu's own window: a press on "二班" by its name went to the window's corner (2026-12-24)."""
        entries = [Part("menu item", name, (0, 32 * n, 80, 32), at=(354, 220 + 32 * n, 80, 32)) for n, name in enumerate(("一班", "二班"))]
        frame = Part("frame", "窗口", (0, 0, 600, 400), [Part("combo box", "一班", (54, 20, 80, 34), [Part("menu", "", (0, 0, 80, 64), entries, at=(354, 220, 80, 64))])],
                     at=(300, 200, 600, 400))
        rows = {e["name"]: e["box"] for e in tree_of(frame).elements({"size": [600, 400]})["elements"] if e.get("choice")}
        self.assertEqual(rows, {"一班": [54, 20, 80, 32], "二班": [54, 52, 80, 32]})
        # GTK 4 says 0, 0 of everything on the screen: its own word is kept.
        for part in (frame, *entries, *frame.parts, *frame.parts[0].parts):
            part.at = (0, 0, *part.place[2:])
        rows = {e["name"]: e["box"] for e in tree_of(frame).elements({"size": [600, 400]})["elements"] if e.get("choice")}
        self.assertEqual(rows["二班"], [0, 32, 80, 32])

    def test_the_entries_of_a_gtk_4_menu_are_called_as_they_read_and_are_where_the_menu_is(self):
        """2026-12-24: none of them had a name, and each was said to lie a hundred points beside the menu: as if that began at its button."""
        def entry(raw, name, y):
            label = Part("invalid", name, (816, y, 60, 32), letters=[(0, 0, 8, 8)] * len(name))
            label.get_name = lambda: ""                    # (it only has a text)
            node = Part(raw, "", (794, y, 169, 32), [Part("panel", "", (794, y, 22, 32))])
            node.get_relation_set = lambda: [labelled(label)]
            return node
        entries = [entry("radio menu item", "自动(A)", 129), entry("menu item", "首选项", 270)]
        menu = Part("menu", "主菜单", (746, 6, 229, 418), [Part("panel", "", (770, 40, 183, 360), entries)])
        frame = Part("frame", "计算器", (0, 0, 900, 700), [Part("push button", "C", (690, 280, 100, 40)), Part("push button", "主菜单", (746, 6, 34, 34), [menu])])
        tree, task = tree_of(frame), {"size": [900, 700], "menus": [[733, 44, 61, 34], [649, 19, 229, 418]]}       # (the first is a hint)
        rows = {(e["role"], e["name"]): e["box"] for e in tree.elements(task)["elements"]}
        self.assertEqual(rows, {("button", "C"): [690, 280, 100, 40], ("button", "主菜单"): [746, 6, 34, 34], ("menu", "主菜单"): [649, 19, 229, 418],
                                ("menuitemradio", "自动(A)"): [697, 142, 169, 32], ("menuitem", "首选项"): [697, 283, 169, 32]})
        # a press by its place, too, is told as one on the entry, and not as one on the button that lies under the menu
        self.assertEqual([tree.at({**task, "point": [781, 299]})["element"][k] for k in ("name", "box")], ["首选项", [697, 283, 169, 32]])

    def test_a_program_that_never_says_what_is_on_has_nothing_that_is_off(self):
        frame = Part("frame", "窗口", (0, 0, 600, 400), [Part("push button", "打开", (10, 10, 80, 30), states=("SHOWING", "VISIBLE"))], states=("SHOWING", "VISIBLE"))
        self.assertNotIn("disabled", tree_of(frame).elements({"size": [600, 400]})["elements"][-1])


class Page:
    """A page that scrolls: a bar that stays at its top, a list of its own that shows two of its eight people, a note and a button far below. It answers at
    once for all it has, scrolls a part into view when it is asked, and its first word on a point is a guess by the boxes, as Chrome's is."""

    def __init__(self, bar=True):
        from types import SimpleNamespace as N
        self.down = self.along = 0
        self.guessed, self.asked = set(), []
        self.bar = Part("section", "顶栏", (0, 0, 600, 50))
        self.people = [Part("push button", f"人{n}") for n in range(8)]
        self.list = Part("section", "", parts=self.people)
        options = [Part("menu item", name, (20, 200, 100, 10), states=("ENABLED",) if name != "停办" else ()) for name in ("请选择", "昆明", "停办", "西安")]
        self.city = Part("combo box", "城市", parts=[Part("menu", "", parts=options, states=())], tag="select", id="r:1")
        self.note, self.send = Part("entry", "备注"), Part("push button", "提交", id="send")
        self.main = Part("section", "", parts=[self.city, self.list, self.note, self.send])
        self.doc = Part("document web", "报名", (0, 0, 600, 400), [self.main, *([self.bar] if bar else [])])
        self.tree = tree_of(Part("frame", "窗口", (0, 0, 600, 400), [self.doc]), self.doc)
        A = self.tree.A
        A.StateType.SELECTED, A.CollectionMatchType, A.CollectionSortOrder = "SELECTED", N(ALL="all", ANY="any", NONE="none"), N(CANONICAL=1)
        A.StateSet, A.MatchRule = N(new=lambda states: states), N(new=lambda *a: a)
        A.Role = type("Role", (), {"__getattr__": lambda self, kind: kind})()
        A.CoordType.WINDOW = 1
        self.tree.document = lambda frame, until: self.doc
        self.every = [part for part in self.walk(self.doc)]
        A.bus = N(node=lambda ref: next((part for part in self.every if (part.dest, part.path) == ref), None))
        for part in self.every:
            part._call = lambda interface, method, args=None, reply=None, part=part: (self.called(part, method, args.unpack() if args is not None else ()),)
            part.get_collection_iface = lambda: N(get_matches=self.matches)
            part.hit = part.get_accessible_at_point
            part.get_accessible_at_point = lambda x, y, kind, part=part: self.at(part, x, y, kind)
        self.lay()

    def walk(self, part):
        yield part
        for inner in part.parts:
            yield from self.walk(inner)

    def lay(self):
        def put(part, x, y, w, h, clip=(0, 400)):
            part.place = part.at = (x, y, w, h)
            part.states = tuple({*part.states, "VISIBLE", "ENABLED"} | {"SHOWING"} - (set() if y < clip[1] and y + h > clip[0] else {"SHOWING"})) \
                if y < clip[1] and y + h > clip[0] else tuple({*part.states, "VISIBLE", "ENABLED"} - {"SHOWING"})
        S, L = self.down, self.along
        put(self.main, 0, -S, 600, 2000), put(self.city, 20, 60 - S, 100, 30), put(self.list, 20, 100 - S, 200, 80)
        for n, person in enumerate(self.people):
            put(person, 20, 100 - S + 40 * n - L, 200, 36, (max(0, 100 - S), min(400, 180 - S)))
        put(self.note, 20, 1500 - S, 200, 30), put(self.send, 20, 1600 - S, 80, 30)

    def called(self, part, method, args):
        self.asked.append((method, part.called))
        b = part.place
        if method == "ScrollTo" and "SHOWING" not in part.states:     # to the edge it is nearest to, in every thing it is in
            if part in self.people:
                n = self.people.index(part)
                self.along = 40 * n if 40 * n < self.along else max(0, 40 * n + 36 - 80)
                self.lay(), self.scroll(part.place[1])
            else:
                self.scroll(b[1] if b[1] < 0 else b[1] + b[3] - 400)
        elif method == "ScrollToPoint":
            up = b[1] - args[2]
            if part in self.people:                                   # what it is in scrolls first
                along = min(max(0, self.along + up), 40 * 8 - 80)
                up, self.along = up - (along - self.along), along
            if part is not self.doc:
                self.scroll(up)
        elif method == "DoAction":
            for option in self.city.parts[0].parts:
                option.states = tuple({*option.states} - {"SELECTED"} | ({"SELECTED"} if option is part else set()))
            return True
        self.lay()
        return True

    def scroll(self, by):
        self.down = min(max(0, self.down + by), 1700)

    def at(self, part, x, y, kind):
        if part.raw == "frame" and (x, y, self.down) not in self.guessed:
            self.guessed.add((x, y, self.down))
            for guess in (*self.people, self.note, self.send):
                b = guess.place
                if b[0] <= x < b[0] + b[2] and b[1] <= y < b[1] + b[3]:
                    return guess
        return part.hit(x, y, kind)

    def matches(self, rule, order, most, deep):
        states, how, attributes, _, roles = rule[:5]
        return [part for part in self.every if (not roles or part.raw.upper().replace(" ", "_") in roles)
                and (how != "none" or not set(states) & set(part.states)) and (how != "all" or set(states) <= set(part.states))
                and all(str(part.attributes.get(key)) == value.replace("\\:", ":") for key, value in attributes.items())]

    def ask(self, op, **task):
        return getattr(self.tree, op)({"web": True, "size": [600, 400], **task})

    def path(self, part):
        return f"{part.dest}:{part.path}"

    def named(self, name):
        return [(e["role"], e["name"], bool(e.get("away"))) for e in self.ask("find", named=name)["elements"]]


class Reading(unittest.TestCase):
    """2026-12-24, a real model asked about an article the user had open beside them: one screen of it at a time, by the page's own list of contents and by
    addresses, the page going up and down before the user's eyes; and a date at its top was corrected at its end."""

    def read(self, *parts):
        page = Page(bar=False)
        page.doc.parts = list(parts)
        for part in parts:
            part.up = page.doc
        page.every = list(page.walk(page.doc))
        return page.ask("reading")

    def test_a_page_is_read_line_by_line_also_what_does_not_show(self):
        away = ("VISIBLE", "ENABLED")
        block = lambda raw, *inside, display="block", **more: Part(raw, parts=[Part("static", one) if isinstance(one, str) else one for one in inside], display=display, **more)  # noqa: E731
        link = lambda name: Part("link", name, parts=[Part("static", name)], display="inline", tag="a")  # noqa: E731
        cell = lambda text: block("table cell", text, display="table-cell")  # noqa: E731
        read = self.read(
            block("landmark", "培训中心", display="flex"),
            block("heading", "从报名到拿证", level="1"),
            block("paragraph", "先看", link("报名"), "，再看", link("更正"), "。"),
            block("section", block("table row", cell("场次"), cell("日期"), display="table-row"), block("table row", cell("第一场"), cell("3 月 13 日"), display="table-row"), display="table"),
            block("list", block("list item", Part("static", "• ", display="inline-block", tag="::marker"), "照片", display="list-item")),
            block("section", "草稿", Part("push button", "改名", display="inline-block"), Part("push button", "删除", display="inline-block")),
            block("section", Part("static", "更正：改到 5 月 29 日", states=away)))
        self.assertEqual(read["lines"], ["培训中心", "# 从报名到拿证", "先看报名，再看更正。", "场次 | 日期", "第一场 | 3 月 13 日", "• 照片", "草稿 [改名] [删除]", "更正：改到 5 月 29 日"])
        self.assertEqual((read["accessible"], read["shown"], read.get("truncated")), (True, [1, 7], None))

    def test_a_field_says_what_stands_in_it_once_and_a_password_never(self):
        held = lambda raw, name, holds, *parts, **more: Part(raw, name, parts=parts, display="inline-block", holds=holds, **more)  # noqa: E731
        ticked = Part("check box", "同意", display="inline-block", states=(*ON, "CHECKED"))
        read = self.read(Part("section", display="block", parts=[
            Part("label", parts=[Part("static", "姓名")], display="inline"), held("entry", "姓名", "测试用户", Part("static", "测试用户")),
            held("password text", "密码", "hunter2", Part("static", "hunter2")), held("combo box", "省份", ""), ticked, Part("static", "同意"), Part("radio button", "上午", display="inline-block")]),
            Part("entry", "回复内容", display="block", holds="第一行\ufffc", parts=[Part("static", "第一行"), Part("paragraph", parts=[Part("static", "第二行")], display="block")]),
            Part("image", "一只猫", display="block"), Part("image", "", display="block"))
        self.assertEqual(read["lines"], ["姓名 [姓名: 测试用户] [省份: ] [x] 同意 [ ]", "第一行", "第二行", "[picture: 一只猫]"])

    def test_what_stays_in_sight_all_the_time_is_not_where_the_page_is(self):
        away = ("VISIBLE", "ENABLED")
        line = lambda n: Part("paragraph", parts=[Part("static", f"第 {n} 段", states=ON if n in (1, 5, 6, 7) else away)], display="block")  # noqa: E731
        self.assertEqual(self.read(*(line(n) for n in range(1, 10)))["shown"], [5, 7])

    def test_the_feed_reads_pages_only(self):
        from types import SimpleNamespace as N
        from card_about import About
        about = About.__new__(About)
        about.deck = N(find=lambda ident: N(id=ident, kind=ident))
        about.look = lambda card, **task: {"accessible": True, "lines": ["一"], "shown": [1, 1], "windows": {}}
        self.assertEqual(about.reading({"card": "web"}), {"ok": True, "card": "web", "accessible": True, "lines": ["一"], "shown": [1, 1]})
        self.assertEqual(about.reading({"card": "app"}), {"ok": True, "card": "app", "accessible": False, "lines": []})


class OutOfView(unittest.TestCase):
    """2026-12-24, a real model on a form of the user's: one name of forty in a list of five lines took it eight steps, a city further down in a page's own
    list of choices four to eight."""

    def test_what_is_out_of_view_is_found_by_its_name_and_by_how_it_is_found_again(self):
        page = Page()
        self.assertEqual(page.named("人7"), [("button", "人7", True)])
        self.assertEqual(page.named("人1"), [("button", "人1", False)])
        self.assertEqual([name for _, name, _ in page.named("人")], [f"人{n}" for n in range(8)])
        self.assertEqual((page.named("昆明"), page.named("没有的"), page.named("")), ([], [], []))         # (an entry of a list of choices is its field's)
        for selector, name in (("#send", "提交"), ("#r\\:1", "城市"), ('role=button[name="人7"]', "人7"), ('role=textbox[name="备注"] >> nth=2', "备注")):
            self.assertEqual([e["name"] for e in page.ask("find", selector=selector)["elements"]], [name])
        self.assertEqual(page.ask("find", selector="#nobody")["elements"], [])

    def test_a_part_is_brought_into_view_and_clear_of_the_bar_that_stays_at_the_top(self):
        page = Page()
        for part in (page.send, page.people[7], page.note, page.people[0], page.people[3], page.city):
            found = page.ask("bring", path=page.path(part))
            self.assertTrue(found["shown"], part.called)
            self.assertIn("SHOWING", part.states)
            x, y, w, h = part.place
            self.assertGreaterEqual(y, 50, part.called)                          # not under the bar, where it would get no press
            self.assertIs(page.tree.hit(page.doc.up, x + w / 2, y + h / 2)[0], part)
            self.assertEqual((found["element"]["name"], found["element"]["box"]), (part.called, [x, y, w, h]))
        self.assertEqual(page.ask("bring", path=":1.7:/part/none"), {"accessible": True})
        page = Page(bar=False)                                                   # nothing in the way: asked once
        page.ask("bring", path=page.path(page.people[7]))
        self.assertEqual(page.asked, [("ScrollTo", "人7")])

    def test_the_first_word_on_a_point_is_a_guess_and_not_what_a_press_goes_by(self):
        """A button under the bar was "pressed" at its middle, and the bar got it."""
        page = Page()
        page.down = 90
        page.lay()
        self.assertEqual(page.people[0].place, (20, 10, 200, 36))
        found = page.ask("elements", target='role=button[name="人0"]')
        self.assertEqual((found["over"], found["elements"][0]["page"]), ("顶栏", True))

    def test_a_choice_in_a_list_of_the_pages_own_is_made_by_the_page(self):
        page = Page()
        done = page.ask("choose", path=page.path(page.city), name="昆明")
        self.assertEqual((done["chosen"], page.asked), (True, [("GrabFocus", "城市"), ("DoAction", "昆明")]))
        for name in ("停办", "拉萨", ""):                                        # what cannot be chosen is not
            self.assertFalse(page.ask("choose", path=page.path(page.city), name=name).get("chosen"))
        self.assertNotIn("chosen", page.ask("choose", path=page.path(page.send), name="昆明"))
        # Its entries are never told as things at a place: open, they lie in a window over the page that scrolls by itself.
        for option in (page.city.parts[0], *page.city.parts[0].parts):
            option.states, option.place = ON, (20, 90, 100, 20)
        rows = [(e["role"], e["name"], e.get("choices")) for e in page.ask("elements")["elements"] if e["role"] in ("combobox", "menuitem")]
        self.assertEqual(rows, [("combobox", "城市", ["请选择", "昆明", "停办", "西安"])])

    def test_the_keyboard_leaves_a_field_without_a_key_and_a_dialog_around_it_is_said(self):
        """Escape shut the list of a field, and the dialog with the whole form in it."""
        page = Page()
        page.note.states += ("FOCUSED",)
        self.assertEqual(page.ask("leave"), {"accessible": True, "left": True, "dialog": False})
        self.assertEqual(page.asked, [("GrabFocus", "报名")])
        page.main.raw = "dialog"
        self.assertTrue(page.ask("leave")["dialog"])
        self.assertNotIn("left", page.ask("leave", web=False))

    def test_what_is_out_of_view_is_told_with_a_look_the_nearest_of_it_by_name(self):
        page = Page()
        page.tree.spell = lambda *a: {"words": []}
        beyond = page.ask("elements", words=True)["beyond"]
        self.assertEqual([e["name"] for e in beyond["named"]], [*(f"人{n}" for n in range(2, 8)), "备注", "提交"])
        self.assertEqual(beyond["more"], 0)
        self.assertNotIn("beyond", page.ask("elements"))
        page.tree.everywhere = lambda *a, **k: [page.send] * 1398
        self.assertEqual(page.ask("elements", words=True)["beyond"], {"named": [], "more": 1398})

    def test_the_feed_refuses_what_did_not_come_into_view_or_cannot_be_chosen(self):
        from types import SimpleNamespace as N
        from card_about import About
        from cards import Refused
        about, card = About.__new__(About), N(kind="web", size=(600, 400))
        element = {"role": "button", "name": "提交", "box": [20, 10, 80, 30]}
        for op, found, code in (("bring", {"accessible": True}, "NO_ELEMENT"), ("bring", {"element": element, "shown": False}, "SCROLLED_AWAY"),
                                ("choose", {}, "NO_ELEMENT"), ("choose", {"element": element, "chosen": False}, "NOT_OFFERED"),
                                ("leave", {"accessible": True}, "NO_ELEMENT")):
            about.look = lambda *a, found=found, **k: found
            with self.assertRaises(Refused) as failure:
                getattr(about, op)(card, {"path": "x", "name": "y"})
            self.assertEqual(failure.exception.code, code)
        about.look = lambda *a, **k: {"element": element, "shown": True, "chosen": True}
        self.assertEqual(about.bring(card, {})[0], [20, 10, 80, 30])
        self.assertEqual(about.choose(card, {})[1]["element"]["name"], "提交")


class Browser(unittest.TestCase):
    """2026-12-24: a link to a page that took three seconds, and the next step pressed the button of that name in the page before it; an address or
    "load it again" sent as keys to a window that was just opened was lost every second time. Both were told as done."""

    def window(self, name="重新加载", says="重新加载此页", url="http://a.example/", busy=False):
        from types import SimpleNamespace as N
        self.back = Part("push button", "返回", states=("SHOWING",), **{"class": "BackForwardButton"})
        self.forward = Part("push button", "前进", **{"class": "BackForwardButton"})
        self.reload = Part("push button", name, **{"class": "ReloadButton", "description": says})
        self.field = Part("entry", "地址和搜索栏", **{"class": "OmniboxViewViews"})
        # (a page may call a thing of its own what it likes)
        self.doc = Part("document web", "页", (0, 80, 600, 400), [Part("push button", "假的", **{"class": "ReloadButton"})], states=ON + (("BUSY",) if busy else ()))
        bar = Part("tool bar", parts=[self.back, self.forward, self.reload, Part("panel", parts=[self.field])])
        self.tree = tree_of(Part("frame", "窗口", (0, 0, 600, 480), [Part("panel", parts=[bar, self.doc])]))
        self.tree.bars, self.tree.idle, self.tree.ident = {}, {"重新加载", "reload"}, lambda frame: frame.path
        self.tree.A.StateType.BUSY = "BUSY"
        self.tree.A.Document = N(get_document_attribute_value=lambda doc, key: url if key == "URI" else "")
        self.doc.get_document_iface = lambda: self.doc
        self.asked = []
        for part in (self.back, self.forward, self.reload, self.field):
            part._call = lambda interface, method, args=None, reply=None, part=part: (self.called(part, method),)
        return self.tree

    def called(self, part, method):
        self.asked.append((method, part.called))
        if method == "GrabFocus":
            part.states += ("FOCUSED",)
        return True

    def loading(self, *a, **k):
        return self.window(*a, **k).where({"web": True})["page"].get("loading")

    def test_a_page_that_is_on_its_way_is_told_from_one_that_is_there_and_from_one_that_still_loads(self):
        self.assertIsNone(self.loading())
        self.assertEqual(self.loading(url=""), "page")                                 # nothing of the first one has come yet
        self.assertIsNone(self.loading(url="about:blank"))
        self.assertEqual(self.loading(says="停止加载此页", busy=True), "rest")
        self.assertEqual(self.loading(says="停止加载此页"), "page")                       # another one, while the old one is there
        self.assertEqual(self.loading(name="Reload", says="Stop loading this page"), "page")

    def test_in_any_other_language_the_button_is_believed_once_it_was_seen_idle_and_never_where_that_does_not_tell(self):
        tree = self.window(name="Neu laden", says="Laden dieser Seite abbrechen")
        self.assertIsNone(tree.where({"web": True})["page"].get("loading"))
        self.reload.attributes["description"] = "Diese Seite neu laden"
        self.assertIsNone(tree.where({"web": True})["page"].get("loading"))
        self.reload.attributes["description"] = "Laden dieser Seite abbrechen"
        self.assertEqual(tree.where({"web": True})["page"].get("loading"), "page")
        tree = self.window(name="Перезагрузить", says="Обновить эту страницу")
        for says in ("Обновить эту страницу", "Остановить загрузку этой страницы"):
            self.reload.attributes["description"] = says
            self.assertIsNone(tree.where({"web": True})["page"].get("loading"))

    def test_the_browser_goes_back_and_loads_again_by_its_own_buttons(self):
        tree = self.window()
        self.assertEqual([tree.press({"what": what, "web": True}) for what in ("back", "forward", "reload", "address", "home")],
                         [{"accessible": True, "able": False}, *[{"accessible": True, "able": True, "done": True}] * 3, {"accessible": True}])
        self.assertEqual(self.asked, [("DoAction", "前进"), ("DoAction", "重新加载"), ("GrabFocus", "地址和搜索栏")])
        # While a page loads that button would stop it: left to the key.
        self.assertEqual([self.window(**now).press({"what": "reload", "web": True}) for now in ({"busy": True}, {"says": "停止加载此页"})], [{"accessible": True}] * 2)

    def test_the_feed_says_so_where_there_is_no_page_in_that_direction(self):
        from types import SimpleNamespace as N
        from card_about import About
        from cards import Refused
        about, card = About.__new__(About), N(kind="web", size=(600, 400))
        for found, done in (({"accessible": True, "able": True, "done": True}, True), ({"accessible": True}, False), ({}, False)):
            about.look = lambda *a, found=found, **k: found
            self.assertEqual(about.bar(card, "back"), done)
        about.look = lambda *a, **k: {"accessible": True, "able": False}
        with self.assertRaises(Refused) as failure:
            about.bar(card, "back")
        self.assertEqual(failure.exception.code, "NOTHING_THERE")

    def test_duplicate_buttons_get_row_context_and_scrollbars_warn(self):
        from types import SimpleNamespace as N
        import card_about   # noqa: PLC0415
        tree = card_about.Tree()
        rows = [
            {"role": "text", "name": "第 1 号 王伟", "box": [20, 40, 120, 24]},
            {"role": "button", "name": "选择", "box": [200, 38, 60, 28]},
            {"role": "text", "name": "第 2 号 李芳", "box": [20, 90, 120, 24]},
            {"role": "button", "name": "选择", "box": [200, 88, 60, 28]},
            {"role": "text", "name": "鱼 ¥28", "box": [20, 150, 70, 24]},
            {"role": "button", "name": "加入", "box": [100, 148, 50, 28]},
            {"role": "text", "name": "虾 ¥45", "box": [170, 150, 70, 24]},
            {"role": "button", "name": "加入", "box": [250, 148, 50, 28]},
        ]
        tree.attach_rows(rows)
        self.assertEqual(rows[1].get("row"), "第 1 号 王伟")
        self.assertEqual(rows[3].get("row"), "第 2 号 李芳")
        self.assertEqual(rows[5].get("row"), "鱼 ¥28")
        self.assertEqual(rows[7].get("row"), "虾 ¥45")

        # Virtualized list scrollbar warning in reading()
        sb = N(get_state_set=lambda: N(contains=lambda s: s == tree.A.StateType.SHOWING),
               get_value_iface=lambda: N(minimumValue=0.0, maximumValue=100.0))
        tree2 = card_about.Tree()
        frame = Part("frame", "列表", parts=[Part("document web", parts=[Part("paragraph", parts=[Part("static", "第1项")])])])
        tree2.frame = lambda task: (frame, (0, 0))
        tree2.page = lambda *a: (frame.get_child_at_index(0), {})
        tree2.everywhere = lambda doc, kinds=(), away=False, **kw: [sb] if kinds == ("SCROLL_BAR",) else ([frame.get_child_at_index(0).get_child_at_index(0).get_child_at_index(0)] if not away else [])
        tree2.state = lambda node, what: True
        got = tree2.reading({"card": "web"})
        self.assertEqual(got.get("scrollables"), 1)
        self.assertTrue(any("virtualized lists" in line for line in got["lines"]))

        # Overflowing LIST container without explicit SCROLL_BAR node (Chromium virtualized lists)
        inner = N(get_component_iface=lambda: N(get_extents=lambda c: N(x=0, y=0, width=400, height=20000)))
        vlist = N(
            get_component_iface=lambda: N(get_extents=lambda c: N(x=0, y=0, width=400, height=300)),
            get_child_count=lambda: 1,
            get_child_at_index=lambda idx: inner,
        )
        tree3 = card_about.Tree()
        tree3.frame = lambda task: (frame, (0, 0))
        tree3.page = lambda *a: (frame.get_child_at_index(0), {})
        def every3(doc, kinds=(), away=False, **kw):
            if kinds == ("SCROLL_BAR",):
                return []
            if kinds == ("LIST", "SCROLL_PANE", "TREE", "TABLE"):
                return [vlist]
            return [frame.get_child_at_index(0).get_child_at_index(0).get_child_at_index(0)] if not away else []
        tree3.everywhere = every3
        tree3.state = lambda node, what: True
        got3 = tree3.reading({"card": "web"})
        self.assertEqual(got3.get("scrollables"), 1)
        self.assertTrue(any("virtualized lists" in line for line in got3["lines"]))


if __name__ == '__main__':
    unittest.main()
