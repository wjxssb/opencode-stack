"""tools/setup-capabilities.py against a stand-in for the capability kernel's command: what is asked for, in which order,
what is left alone, and what is said when something does not work."""
import importlib.util, io, json, os, stat, sys, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('setup_capabilities', HERE / 'setup-capabilities.py')
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)

CAPCTL = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ['OPENCODE_CAP_ROOT']); st = root / 'kernel/state.json'; st.parent.mkdir(parents=True, exist_ok=True)
caps = json.loads(st.read_text())['caps'] if st.exists() else {}
cmd, args = sys.argv[1], sys.argv[2:]
with open(root / 'calls', 'a') as f: f.write(' '.join([cmd, *[a for a in args if not a.startswith(('/', '{'))]]) + '\n')
opt = lambda n: args[args.index(n) + 1]
fail = json.loads(os.environ.get('FAIL', '{}'))
def out(d): st.write_text(json.dumps({'caps': caps})); print(json.dumps(d)); sys.exit(0 if d['ok'] else 1)
cid = opt('--id') if '--id' in args else None
if cid and fail.get(cid) == cmd: out({'ok': False, 'error': {'code': 'BROKEN', 'message': 'it does not', 'stderr': 'Traceback\nno numpy\n', 'next_action': 'mend it'}})
if cmd == 'register': caps.setdefault(json.loads((Path(opt('--source')) / 'capability.json').read_text())['id'], {'versions': {}, 'state': 'draft'}); out({'ok': True})
if cmd == 'build':
    v = json.loads((Path(opt('--source')) / 'capability.json').read_text())['version']; tier = {'asks': [{'kind': 'gui', 'names': []}] if cid != 'media' else []}
    caps[cid]['versions'].setdefault(v, {'status': 'built', 'tier': tier}); out({'ok': True, 'version': v, 'tier': tier})
if cmd == 'record': caps[cid]['approved'] = json.loads(opt('--record')); out({'ok': True})
if cmd == 'test':
    if caps[cid]['versions'][opt('--version')]['tier']['asks'] and not caps[cid].get('approved'): out({'ok': False, 'error': {'code': 'NOT_APPROVED'}})
    caps[cid]['versions'][opt('--version')]['status'] = 'tested'; out({'ok': True})
if cmd == 'commit':
    if caps[cid]['versions'][opt('--version')]['status'] == 'built': out({'ok': False, 'error': {'code': 'NOT_TESTED'}})
    caps[cid].update(active=opt('--version'), state='active'); out({'ok': True})
if cmd == 'admission':
    if '--establish' in args: (root / 'established').touch()
    out({'ok': True, 'established': {} if not (root / 'established').exists() else {'at': 1}})
if cmd == 'desired': out({'ok': True, 'servers': {i: {'version': c['active']} for i, c in caps.items() if c.get('state') == 'active'}})
out({'ok': True})
'''


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.kernel = self.home / 'plugins/opencode-capability-kernel/0.2.17'
        self.root = self.home / '.local/share/opencode-capabilities'
        self.root.mkdir(parents=True)
        (self.kernel / 'capkit').mkdir(parents=True)
        (self.kernel / 'capkit/capctl.py').write_text(CAPCTL)
        self.source('gimp', '0.2.0'), self.source('kdenlive', '0.1.26')
        self.config = self.home / 'opencode.jsonc'
        self.config.write_text(f'// "capctl": "/old/capkit/capctl.py"\n{{"options": {{"root": "{self.root}",\n "capctl": "{self.kernel}/capkit/capctl.py"}}}}\n')
        for name, value in (('HOME', self.home), ('MEDIA', self.home / 'media')):
            p = mock.patch.object(sc, name, value)
            p.start(), self.addCleanup(p.stop)
        real = sc.subprocess.run
        p = mock.patch.object(sc.subprocess, 'run', lambda cmd, **kw: None if cmd[0] == 'systemctl' else real(cmd, **kw))
        p.start(), self.addCleanup(p.stop)

    def source(self, cid, version, needs=()):
        d = self.kernel / 'capabilities' / cid
        d.mkdir(parents=True, exist_ok=True)
        (d / 'capability.json').write_text(json.dumps({'id': cid, 'version': version, 'dependencies': {'binaries': list(needs)}}))

    def run_it(self, *args, **env):
        said = io.StringIO()
        with mock.patch.object(sc, 'configured', lambda was=sc.configured: was(self.config)), mock.patch.object(sys, 'argv', ['x', *args]), \
                mock.patch.dict(os.environ, env), redirect_stdout(said):
            code = sc.main()
        calls = (self.root / 'calls').read_text().splitlines() if (self.root / 'calls').exists() else []
        (self.root / 'calls').unlink(missing_ok=True)
        return code, said.getvalue(), calls

    def caps(self):
        return json.loads((self.root / 'kernel/state.json').read_text())['caps']

    def test_a_new_machine_gets_them_on_and_a_second_run_changes_nothing(self):
        code, said, calls = self.run_it()
        self.assertEqual(code, 0, said)
        self.assertEqual([c.split()[0] for c in calls if 'gimp' in c or c == 'register --source'][:5], ['register', 'build', 'record', 'test', 'commit'])
        self.assertEqual({i: c['state'] for i, c in self.caps().items()}, {'gimp': 'active', 'kdenlive': 'active'})
        self.assertEqual(self.caps()['gimp']['approved']['escalations'], ['gui'])
        code, said, calls = self.run_it()
        self.assertEqual(code, 0)
        self.assertEqual(said.count('on already'), 2)
        self.assertFalse([c for c in calls if c.split()[0] in ('test', 'commit', 'record', 'admission')])

    def test_a_newer_release_replaces_the_version_that_is_on(self):
        self.run_it()
        self.source('gimp', '0.3.0')
        code, said, _ = self.run_it('gimp')
        self.assertEqual((code, self.caps()['gimp']['active']), (0, '0.3.0'))
        self.assertIn('was 0.2.0', said)

    def test_what_the_user_switched_off_stays_off(self):
        self.run_it()
        d = {'caps': self.caps()}
        d['caps']['kdenlive']['state'] = 'disabled'
        (self.root / 'kernel/state.json').write_text(json.dumps(d))
        self.source('kdenlive', '0.2.0')
        code, said, _ = self.run_it()
        self.assertEqual((code, self.caps()['kdenlive']['state'], self.caps()['kdenlive']['active']), (0, 'disabled', '0.1.26'))
        self.assertIn('switched off', said)
        self.assertEqual(self.run_it('--check')[0], 0)
        self.assertEqual((self.run_it('kdenlive')[0], self.caps()['kdenlive']['active'], self.caps()['kdenlive']['state']), (0, '0.2.0', 'active'))

    def test_one_that_fails_is_named_with_its_reason_and_the_others_go_on(self):
        code, said, _ = self.run_it(FAIL='{"gimp": "test"}')
        self.assertEqual((code, self.caps()['kdenlive']['state']), (1, 'active'))
        self.assertIn('gimp: not on. test: BROKEN it does not no numpy -> mend it', said)
        self.assertEqual(self.run_it('--check')[0], 1)
        self.assertEqual(self.run_it()[0], 0)

    def test_an_older_registry_is_put_aside_first_and_a_lone_fence_is_not_one(self):
        (self.root / 'registry.json').mkdir()
        self.assertFalse([c for c in self.run_it('gimp')[2] if c.startswith('admission')])
        (self.root / 'registry.json').rmdir()
        (self.root / 'registry.json').write_text('{}')
        self.assertIn('admission --establish', self.run_it('gimp')[2])
        self.assertNotIn('admission --establish', self.run_it('gimp')[2])

    def test_a_program_that_is_not_installed_is_left_out_not_a_failure(self):
        self.source('kdenlive', '0.1.26', ['~/.local/opt/kdenlive/AppRun'])
        code, said, _ = self.run_it()
        self.assertEqual((code, set(self.caps())), (0, {'gimp'}))
        self.assertIn('kdenlive: left out', said)

    def test_check_changes_nothing_and_says_so(self):
        code, said, calls = self.run_it('--check')
        self.assertEqual(code, 1)
        self.assertEqual({c.split()[0] for c in calls}, {'desired', 'caps'})
        self.assertIn('gimp: not on', said)

    def test_no_kernel_in_the_configuration_or_on_the_disk(self):
        (self.kernel / 'capkit/capctl.py').unlink()
        code, said, _ = self.run_it()
        self.assertEqual(code, 1)
        self.assertIn('is not installed', said)
        self.config.write_text('{}')
        self.assertIn('names 0 capability kernels', self.run_it()[1])


if __name__ == '__main__':
    unittest.main()
