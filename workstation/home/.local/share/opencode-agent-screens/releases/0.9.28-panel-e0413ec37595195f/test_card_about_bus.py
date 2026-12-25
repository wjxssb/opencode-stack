"""card_about.Tree never asks a program for its whole accessibility cache (org.a11y.atspi.Cache.GetItems): GNOME Shell died of that on 2026-11-28.
On a D-Bus daemon of the test's own with fake_atspi.py; the user's buses are never touched (the environment is replaced)."""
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
        self.assertIn('Collection.GetMatches', calls)
        self.assertNotIn('Cache.GetItems', calls)
        self.assertNotIn('Application.GetApplicationBusAddress', calls)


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
        tree.frame = lambda t: (frame, (0, 0))
        tree.page = lambda *a: (doc, {"viewport": [0, 0, 20, 20]})
        tree.role = lambda n: ("document web", "document") if n is doc else ("entry", "textbox")
        tree.box = lambda n: (0, 0, 18, 18)
        tree.describe = lambda n, *a, **kw: {"id": "name", "role": "textbox", "box": [1, 1, 5, 5]}
        result = tree.elements({"web": True, "target": "#name", "size": [20, 20]})
        self.assertEqual([r["selector"] for r in result["elements"]], ["#name"])


if __name__ == '__main__':
    unittest.main()
