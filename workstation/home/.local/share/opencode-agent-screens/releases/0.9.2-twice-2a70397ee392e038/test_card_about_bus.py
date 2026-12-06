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


if __name__ == '__main__':
    unittest.main()
