"""Relocation: a snapshot captured for one home installs for another. Text files that name the old home are rewritten
(`rl`), files that record their sha256 are resealed (`seal`, to a fixed point), absolute symlinks follow the new home,
and --verify plus a second install accept the result without moving anything aside.

  python3 -m unittest test_install_relocate
"""
import os, tempfile, unittest
from pathlib import Path

import installtest as it
from test_install_race import rmtree

OLD = '/home/fixture-user'
NEW = '/home/someone-else'


def entries(newer=b''):
    """`newer`: the same files as a later snapshot has them, with that in the unit."""
    rows, git, pack = it.default_entries()

    def f(p, data, **extra):
        rows.append({'p': p, 't': 'f', 'm': 0o644, 'mt': it.MT + len(p), 'z': len(data), 'h': it.sha(data), 'k': 'git',
                     **extra})
        git[p] = data
        return it.sha(data)

    unit = (f'[Service]\nExecStart={OLD}/app/bin/tool --sock /run/user/{os.getuid()}/x.sock\n'
            f'Environment=KEEP={OLD}x/not-a-home\n').encode() + newer
    h_unit = f('app/unit.service', unit, rl=1)
    manifest = f'{{"files": {{"app/unit.service": "{h_unit}"}}}}\n'.encode()
    h_manifest = f('app/lib/manifest.json', manifest, seal=[h_unit])
    top = f'{{"manifest_sha256": "{h_manifest}", "unit": "{h_unit}"}}\n'.encode()
    f('app/lib/top.json', top, seal=sorted([h_manifest, h_unit]))
    rows.append({'p': 'app/home-link', 't': 'l', 'm': 0o777, 'mt': it.MT, 'l': f'{OLD}/app/bin/tool'})
    return rows, git, pack


class Relocate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ocsetup-relocate-')
        self.addCleanup(rmtree, self.tmp)
        self.fx = it.build(self.tmp, home=OLD, entries=entries())
        self.t = self.fx['target']

    def install(self, *args):
        return it.run_installer(self.fx, '--as-home', NEW, '--skip-system', '--skip-services', *args)

    def test_paths_rewritten_and_hashes_resealed(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        unit = (self.t / 'app/unit.service').read_bytes()
        self.assertIn(f'ExecStart={NEW}/app/bin/tool'.encode(), unit)
        self.assertIn(f'KEEP={OLD}x/not-a-home'.encode(), unit)  # a longer name that only starts like the home stays
        manifest = (self.t / 'app/lib/manifest.json').read_bytes()
        self.assertIn(it.sha(unit).encode(), manifest)
        top = (self.t / 'app/lib/top.json').read_bytes()
        self.assertIn(it.sha(manifest).encode(), top)
        self.assertIn(it.sha(unit).encode(), top)
        self.assertEqual(os.readlink(self.t / 'app/home-link'), f'{NEW}/app/bin/tool')
        self.assertEqual((self.t / 'app/README.md').read_bytes(), b'fixture readme\n')  # untouched without `rl`

    def test_verify_and_second_install_accept_the_result(self):
        self.assertEqual(self.install().returncode, 0)
        before = it.snapshot_tree(self.t)
        v = self.install('--verify')
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertFalse([p for p in it.snapshot_tree(self.t) if 'before-opencode-setup' in p])
        after = it.snapshot_tree(self.t)
        for p in ('app/unit.service', 'app/lib/manifest.json', 'app/lib/top.json'):
            self.assertEqual(before[p][3], after[p][3], p)

    def test_a_newer_snapshot_replaces_what_the_older_one_had_rewritten(self):
        self.assertEqual(self.install().returncode, 0)
        later = tempfile.mkdtemp(prefix='ocsetup-relocate-')
        self.addCleanup(rmtree, later)
        self.fx = {**it.build(later, home=OLD, entries=entries(b'Environment=NEWER=1\n')), 'target': self.t}
        v = self.install('--verify')
        self.assertEqual(v.returncode, 1, 'the older files must not pass for the newer ones')
        self.assertIn('content app/unit.service', v.stdout + v.stderr)
        for _ in range(2):  # the second time everything is in place
            r = self.install()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            unit = (self.t / 'app/unit.service').read_bytes()
            self.assertIn(b'NEWER=1', unit)
            self.assertIn(f'ExecStart={NEW}/app/bin/tool'.encode(), unit)
            manifest = (self.t / 'app/lib/manifest.json').read_bytes()
            self.assertIn(it.sha(unit).encode(), manifest)
            self.assertIn(it.sha(manifest).encode(), (self.t / 'app/lib/top.json').read_bytes())
            self.assertEqual(self.install('--verify').returncode, 0)
        kept = [p for p in it.snapshot_tree(self.t) if 'before-opencode-setup' in p]
        self.assertEqual(len(kept), 3, kept)

    def test_same_home_changes_nothing(self):
        r = it.run_installer(self.fx, '--as-home', OLD, '--skip-system', '--skip-services')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f'ExecStart={OLD}/app/bin/tool'.encode(), (self.t / 'app/unit.service').read_bytes())
        self.assertEqual(os.readlink(self.t / 'app/home-link'), f'{OLD}/app/bin/tool')


if __name__ == '__main__':
    unittest.main()
