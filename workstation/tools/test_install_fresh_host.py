"""Fresh-host adjustments of tools/install.py: the Kernel's plain mode on a host without the protected Kernel's state,
and --keep-local-model. Each test installs a synthetic snapshot (tools/installtest.py) into its own temporary target.

  python3 -m unittest test_install_fresh_host
"""
import json, os, stat, tempfile, unittest
from pathlib import Path

import installtest as it
from test_install_race import rmtree

HOME = '/home/fixture-user'
STATE = '.local/state/opencode-setup'
CONFIG = '.config/opencode/opencode.jsonc'
LINK = '.config/user-tmpfiles.d/cwk-kernel-socket.conf'
UNIT = '.config/systemd/user/cwk-plain.service'
PROTECTED = f'{HOME}/.local/state/cwk/protected'
PLAIN_SOCKET = f'{HOME}/.local/state/cwk/plain/kernel.sock'


def config_text():
    return json.dumps({
        'model': 'zai-coding-plan/glm-5.3-flash',
        'agent': {'build': {'model': {'providerID': 'local-qwen-auto', 'id': 'qwen-27b'}}},
        'plugin': [
            {'package': f'{HOME}/.local/share/opencode-plugins/kernel/fixture',
             'options': {'socket': f'{PROTECTED}/kernel.sock', 'autoJoinExcludeAgents': ['reviewer']}},
            {'package': f'{HOME}/.local/share/opencode-supertask/releases/fixture',
             'options': {'localIntegration': True,
                         'canonical': {'socket': f'{PROTECTED}/supertask/scope.sock',
                                       'bearerFile': f'{PROTECTED}/secrets/supertask.bearer'}}}]}, indent=2) + '\n'


def entries(revive=False):
    rows, git, pack = it.default_entries()
    rows = [r for r in rows if r['p'] != CONFIG]

    def f(p, data, m=0o644):
        rows.append({'p': p, 't': 'f', 'm': m, 'mt': it.MT + len(p), 'z': len(data), 'h': it.sha(data), 'k': 'git'})
        git[p] = data

    for d in ('.config', '.config/user-tmpfiles.d'):
        rows.append({'p': d, 't': 'd', 'm': 0o755, 'mt': it.MT})
    f(CONFIG, config_text().encode(), 0o600)
    f(LINK, (f'd %t/cwk 0700 - - -\nL+ %t/cwk/kernel.sock - - - - {PROTECTED}/kernel.sock\n').encode())
    if revive:
        for d in ('.local', '.local/share', '.local/share/cwk', '.local/share/cwk/two-host',
                  '.local/share/cwk/two-host/revive'):
            rows.append({'p': d, 't': 'd', 'm': 0o755, 'mt': it.MT})
        f('.local/share/cwk/two-host/revive/cwk-revive.py', b'# fixture\n', 0o755)
    return rows, git, pack


class FreshHost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ocsetup-fresh-')
        self.addCleanup(rmtree, self.tmp)

    def build(self, **kw):
        self.fx = it.build(self.tmp, home=HOME, entries=entries(**kw))
        self.t = self.fx['target']

    def install(self, *args):
        r = it.run_installer(self.fx, *args)
        self.assertEqual(r.returncode, 0, f'\n--- exit {r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}')
        return r

    def config(self):
        return json.loads((self.t / CONFIG).read_text())

    def test_without_protected_state_the_kernel_runs_plain(self):
        self.build()
        r = self.install()
        self.assertIn('Kernel: plain mode', r.stdout + r.stderr)
        c = self.config()
        kernel, supertask = c['plugin']
        self.assertEqual(kernel['options']['socket'], PLAIN_SOCKET)
        self.assertEqual(kernel['options']['autoJoinExcludeAgents'], ['reviewer'])     # the rest is kept
        self.assertEqual(supertask['options'], {'localIntegration': True})              # no canonical mode
        self.assertEqual(c['agent']['build']['model'], {'providerID': 'zai-coding-plan', 'id': 'glm-5.3'})
        self.assertEqual(stat.S_IMODE((self.t / CONFIG).stat().st_mode), 0o600)
        self.assertIn(f'L+ %t/cwk/kernel.sock - - - - {PLAIN_SOCKET}', (self.t / LINK).read_text())
        unit = (self.t / UNIT).read_text()
        for line in ('Environment=CWK_SOCKET=%h/.local/state/cwk/plain/kernel.sock',
                     'Environment=CWK_STATE_DIR=%h/.local/state/cwk/plain',
                     'ExecStart=%h/.local/share/cwk/current/cwkd', 'WantedBy=default.target'):
            self.assertIn(line, unit)
        wants = self.t / '.config/systemd/user/default.target.wants/cwk-plain.service'
        self.assertEqual(Path(os.readlink(wants)), self.t / UNIT)
        daemon = self.t / '.local/state/cwk/plain/daemon.json'
        self.assertEqual(stat.S_IMODE(daemon.stat().st_mode), 0o600)
        self.assertEqual(json.loads(daemon.read_text())['revive']['opencode'][0], f'{HOME}/.local/bin/opencode')
        record = {x['path']: x for x in json.loads((self.t / STATE / 'host-adjustments.json').read_text())}
        self.assertEqual(set(record), {CONFIG, LINK})
        self.assertIn('without canonical mode', record[CONFIG]['why'])
        self.assertIn('glm-5.3', record[CONFIG]['why'])
        captured = {r['p']: r['h'] for r in self.fx['rows'] if 'h' in r}
        self.assertEqual(record[CONFIG]['before'], captured[CONFIG])
        self.install('--verify')
        # a second install writes the captured files back and adjusts them again: same result, verify still passes
        before = {p: (self.t / p).read_bytes() for p in (CONFIG, LINK, UNIT)}
        self.install()
        self.assertEqual({p: (self.t / p).read_bytes() for p in (CONFIG, LINK, UNIT)}, before)
        again = {x['path']: x for x in json.loads((self.t / STATE / 'host-adjustments.json').read_text())}
        self.assertEqual(again[CONFIG]['before'], captured[CONFIG])
        self.install('--verify')

    def test_keep_local_model_keeps_the_local_roles(self):
        self.build()
        self.install('--keep-local-model')
        c = self.config()
        self.assertEqual(c['agent']['build']['model'], {'providerID': 'local-qwen-auto', 'id': 'qwen-27b'})
        self.assertEqual(c['plugin'][0]['options']['socket'], PLAIN_SOCKET)
        record = json.loads((self.t / STATE / 'host-adjustments.json').read_text())
        self.assertNotIn('glm-5.3', next(x for x in record if x['path'] == CONFIG)['why'])
        self.install('--verify')

    def test_a_host_with_the_protected_state_keeps_the_captured_kernel(self):
        self.build()
        (self.t / '.local/state/cwk/protected').mkdir(parents=True, mode=0o700)
        (self.t / '.local/state/cwk/protected/host.json').write_text('{}')
        r = self.install()
        self.assertNotIn('Kernel: plain mode', r.stdout + r.stderr)
        c = self.config()
        self.assertEqual(c['plugin'][0]['options']['socket'], f'{PROTECTED}/kernel.sock')
        self.assertIn('canonical', c['plugin'][1]['options'])
        self.assertEqual(c['agent']['build']['model'], {'providerID': 'zai-coding-plan', 'id': 'glm-5.3'})
        self.assertIn(f'{PROTECTED}/kernel.sock', (self.t / LINK).read_text())
        self.assertFalse((self.t / UNIT).exists())
        self.assertFalse((self.t / '.local/state/cwk/plain').exists())
        self.install('--verify')

    def test_plain_daemon_revives_through_cwk_revive_when_it_is_there(self):
        self.build(revive=True)
        self.install()
        revive = json.loads((self.t / '.local/state/cwk/plain/daemon.json').read_text())['revive']['opencode']
        self.assertEqual(revive[:3], ['/usr/bin/python3', '-I', f'{HOME}/.local/share/cwk/two-host/revive/cwk-revive.py'])
        self.assertIn(f'{HOME}/.local/bin/opencode', revive)

    def test_private_display_gets_its_own_x_authority(self):
        self.build()
        r = self.install()
        auth = self.t / '.local/state/opencode-browser-private-display/Xauthority'
        self.assertEqual(stat.S_IMODE(auth.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(auth.parent.stat().st_mode), 0o700)
        raw = auth.read_bytes()

        def fields(b):
            out, i = [], 2
            while i < len(b):
                n = int.from_bytes(b[i:i + 2], 'big')
                out.append(b[i + 2:i + 2 + n])
                i += 2 + n
            return out
        self.assertEqual(int.from_bytes(raw[:2], 'big'), 256)                    # FamilyLocal, like `xauth add :418 .`
        host, number, name, cookie = fields(raw)
        self.assertEqual((host, number, name, len(cookie)), (os.uname().nodename.encode(), b'418', b'MIT-MAGIC-COOKIE-1', 16))
        self.assertNotIn(cookie.hex(), r.stdout + r.stderr)                     # the value is never logged
        made = json.loads((self.t / STATE / 'provisioned-secrets.json').read_text())
        self.assertIn('.local/state/opencode-browser-private-display/Xauthority', [x['path'] for x in made])
        self.install()
        self.assertEqual(auth.read_bytes(), raw)                                   # never replaced once it is there
        self.install('--verify')

    def test_an_existing_x_authority_is_left_alone(self):
        self.build()
        auth = self.t / '.local/state/opencode-browser-private-display/Xauthority'
        auth.parent.mkdir(parents=True, mode=0o700)
        auth.write_bytes(b'existing')
        self.install()
        self.assertEqual(auth.read_bytes(), b'existing')


if __name__ == '__main__':
    unittest.main()
