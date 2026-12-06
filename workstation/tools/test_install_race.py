"""Races, crashes and hostile targets for tools/install.py.

Each test builds a synthetic snapshot (tools/installtest.py) in its own temporary directory and runs the installer
from it with HOME pointed there too, so the real home directory is never touched. "outside" is a directory next to
the target that an attacker would like the installer to write into; every test checks it is left exactly as it was.

  python3 -m unittest discover -s tools -t tools -p 'test_install*.py'
  OCSETUP_STRESS=10 python3 -m unittest test_install_race.Stress     (more iterations)
"""
import json, os, random, shutil, signal, stat, subprocess, sys, tempfile, time, unittest
from pathlib import Path

import installtest as it

EXIT_UNSAFE, EXIT_LOCKED = 3, 75
STRESS = int(os.environ.get('OCSETUP_STRESS', '1'))
STATE = '.local/state/opencode-setup'


def rmtree(path):
    def onerror(func, p, exc):
        try:
            os.chmod(os.path.dirname(p), 0o700)
            os.chmod(p, 0o700)
        except OSError:
            pass
        try:
            func(p)
        except OSError:
            pass
    shutil.rmtree(path, onerror=onerror)


class Base(unittest.TestCase):
    bulk = 20

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ocsetup-test-')
        self.addCleanup(rmtree, self.tmp)
        self.fx = self.build()
        it.prepare_outside(self.fx['outside'])
        self.outside0 = it.outside_state(self.fx['outside'])

    def fresh(self, **kw):
        """Throw away the fixture and start again (for loops over cases inside one test)."""
        rmtree(self.tmp)
        self.fx = self.build(**kw)
        it.prepare_outside(self.fx['outside'])
        self.outside0 = it.outside_state(self.fx['outside'])

    def build(self, sub='', **kw):
        return it.build(os.path.join(self.tmp, sub) if sub else self.tmp, bulk=kw.pop('bulk', self.bulk), **kw)

    def install(self, *args, fx=None, **kw):
        return it.run_installer(fx or self.fx, *args, **kw)

    def out(self, r):
        return f'\n--- exit {r.returncode}\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}'

    def assertOutsideUntouched(self, ref=None):
        self.assertEqual(it.outside_state(self.fx['outside']), ref or self.outside0)

    def assertInstalled(self, fx=None):
        fx = fx or self.fx
        r = self.install('--verify', fx=fx)
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertEqual(it.temp_leftovers(fx['target']), [])

    def journal(self, fx=None):
        return it.journal_files((fx or self.fx)['target'])

    def active_journal(self, fx=None):
        return 'install-journal.jsonl' in self.journal(fx)


class Positive(Base):
    def test_fresh_install_verify_and_idempotent_rerun(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertInstalled()
        t = self.fx['target']
        self.assertEqual((t / 'app/lib/hard.bin').stat().st_ino, (t / 'app/lib/data.bin').stat().st_ino)
        self.assertNotEqual((t / 'app/lib/copy.bin').stat().st_ino, (t / 'app/lib/data.bin').stat().st_ino)
        self.assertEqual(os.readlink(t / 'app/current'), 'lib')
        self.assertEqual(stat.S_IMODE((t / 'app/lib/deep/er').stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((t / 'app/bin/tool').stat().st_mode), 0o755)
        self.assertEqual((t / 'app/README.md').stat().st_mtime_ns, it.MT + len('app/README.md'))
        before = {k: v + (os.lstat(t / k).st_mtime_ns,) for k, v in it.snapshot_tree(t).items()}
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        after = {k: v + (os.lstat(t / k).st_mtime_ns,) for k, v in it.snapshot_tree(t).items()}
        self.assertEqual(before, after)  # same inodes, modes, contents and mtimes: nothing rewritten
        last = sorted((t / STATE).glob('journal-*-ok.jsonl'), key=os.path.getmtime)[-1]
        recs = [json.loads(x) for x in last.read_text().splitlines()]
        self.assertEqual([x for x in recs if 'op' not in x], [])  # the re-run announced no change at all
        self.assertOutsideUntouched()

    def test_dry_run_changes_nothing(self):
        r = self.install('--dry-run')
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertFalse(self.fx['target'].exists())
        self.install()
        (self.fx['target'] / 'app/README.md').chmod(0o600)
        before = it.snapshot_tree(self.fx['target'], skip_state=False)
        r = self.install('--dry-run')
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertIn('would set mode/mtime', r.stdout)
        self.assertEqual(it.snapshot_tree(self.fx['target'], skip_state=False), before)

    def test_existing_entries_are_kept_aside_and_backups_never_overwritten(self):
        t = self.fx['target']
        (t / 'app/bin').mkdir(parents=True)
        (t / 'app/README.md').write_bytes(b'user version\n')
        (t / 'app/README.md.before-opencode-setup-FIXEDSTAMP').write_bytes(b'older backup\n')
        (t / 'app/lib').write_bytes(b'a file where the snapshot has a directory\n')
        res = it.run_scenario(self.fx, 'plain', extra={'stamp': 'FIXEDSTAMP'})
        self.assertEqual(res['exit'], 0, res['stdout'] + res['stderr'])
        self.assertEqual((t / 'app/README.md.before-opencode-setup-FIXEDSTAMP').read_bytes(), b'older backup\n')
        self.assertEqual((t / 'app/README.md.before-opencode-setup-FIXEDSTAMP-1').read_bytes(), b'user version\n')
        self.assertEqual((t / 'app/README.md').read_bytes(), b'fixture readme\n')
        self.assertEqual((t / 'app/lib.before-opencode-setup-FIXEDSTAMP').read_bytes(),
                         b'a file where the snapshot has a directory\n')
        self.assertTrue((t / 'app/lib').is_dir())
        self.assertInstalled()

    def test_matching_file_with_other_mode_is_replaced_with_preimage(self):
        self.install()
        f = self.fx['target'] / 'app/README.md'
        ino = f.stat().st_ino
        f.chmod(0o600)
        os.utime(f, ns=(1, 1))
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertNotEqual(f.stat().st_ino, ino)
        backups = list(f.parent.glob(f.name + '.before-opencode-setup-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_ino, ino)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o644)
        self.assertIn('1 with mode/mtime fixed', r.stdout)

    def test_metadata_replacement_preserves_snapshot_hardlink_group(self):
        self.install()
        first = self.fx['target']/'app/lib/data.bin'
        second = self.fx['target']/'app/lib/hard.bin'
        first.chmod(0o600)
        old = first.stat().st_ino
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertEqual(first.stat().st_ino, second.stat().st_ino)
        self.assertNotEqual(first.stat().st_ino, old)
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o644)
        backups = list(first.parent.glob('*.before-opencode-setup-*'))
        self.assertEqual(len(backups), 2)
        self.assertTrue(all(f.stat().st_ino == old for f in backups))
        self.assertTrue(all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in backups))
        self.assertInstalled()

    def test_idempotent_rerun_does_not_rewrite_directory_metadata(self):
        self.install()
        directory = self.fx['target']/'app/lib'
        os.utime(directory, ns=(1234567890, 1234567890))
        before = directory.stat()
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        after = directory.stat()
        self.assertEqual((after.st_mode, after.st_mtime_ns, after.st_ctime_ns),
                         (before.st_mode, before.st_mtime_ns, before.st_ctime_ns))

    def test_verify_reports_tampering(self):
        self.install()
        (self.fx['target'] / 'app/bin/tool').write_bytes(b'changed\n')
        r = self.install('--verify')
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('content app/bin/tool', r.stdout)

    def test_rollback_without_interrupted_run_is_a_no_op(self):
        self.install()
        before = it.snapshot_tree(self.fx['target'])
        r = self.install('--rollback')
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertIn('nothing to roll back', r.stdout)
        self.assertEqual(it.snapshot_tree(self.fx['target']), before)


class Fetch(Base):
    """The pack download path, with a stand-in for curl that 'downloads' from a local release directory."""

    def fake_gh(self, release, wrong=False):
        bin_dir = Path(self.tmp) / 'bin'
        bin_dir.mkdir(exist_ok=True)
        curl = bin_dir / 'curl'
        curl.write_text('#!/bin/sh\n'
                        '# curl -fL ... https://github.com/R/releases/download/TAG/NAME  (output on stdout)\n'
                        'for a in "$@"; do url=$a; done\n'
                        'name=${url##*/}\n'
                        f'echo "$(pwd)" > {Path(self.tmp) / "gh-cwd"}\n'
                        + (f'printf corrupt\n' if wrong else f'cat "{release}/$name"\n'))
        curl.chmod(0o755)
        return {'PATH': f'{bin_dir}:{os.environ.get("PATH", "")}'}

    def test_download_goes_through_a_private_directory_and_is_verified(self):
        release = Path(self.tmp) / 'release'
        shutil.move(str(self.fx['packs']), release)
        r = it.run_installer(self.fx, env=it.env_for(self.fx, self.fake_gh(release)))
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertIn('downloading pack-0.tar.zst', r.stdout)
        self.assertEqual((self.fx['packs'] / 'pack-0.tar.zst').read_bytes(), (release / 'pack-0.tar.zst').read_bytes())
        self.assertEqual([p.name for p in self.fx['packs'].iterdir()], ['pack-0.tar.zst'])
        self.assertTrue((Path(self.tmp) / 'gh-cwd').exists())  # output is an anonymous descriptor, no named download directory
        self.assertInstalled()

    def test_bad_download_is_refused_and_leaves_nothing(self):
        release = Path(self.tmp) / 'release'
        shutil.move(str(self.fx['packs']), release)
        r = it.run_installer(self.fx, env=it.env_for(self.fx, self.fake_gh(release, wrong=True)))
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('does not match its sha256', r.stdout + r.stderr)
        self.assertEqual(list(self.fx['packs'].iterdir()), [])

    def test_symlink_in_the_cache_is_replaced_not_followed(self):
        release = Path(self.tmp) / 'release'
        shutil.move(str(self.fx['packs']), release)
        self.fx['packs'].mkdir()
        (self.fx['packs'] / 'pack-0.tar.zst').symlink_to(self.fx['outside'] / 'secret')
        r = it.run_installer(self.fx, env=it.env_for(self.fx, self.fake_gh(release)))
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertFalse((self.fx['packs'] / 'pack-0.tar.zst').is_symlink())
        self.assertOutsideUntouched()


class RealHome(Base):
    """A real install (no --target-root) into $HOME, with HOME pointed at a scratch directory and a stand-in docker
    that records what `docker load` reads. --skip-system and --skip-services keep sudo and systemctl out of it."""

    def test_existing_untagged_image_is_not_reloaded(self):
        home = Path(self.tmp) / 'home'
        fx = self.build('real-dangling', home=str(home), docker_image=it.blob('docker image tar', 1024))
        home.mkdir()
        cache = home / '.cache/opencode-setup/packs'
        cache.mkdir(parents=True)
        shutil.copy2(fx['packs'] / 'pack-0.tar.zst', cache)
        bin_dir = Path(self.tmp) / 'bin'
        bin_dir.mkdir()
        record = Path(self.tmp) / 'docker-calls'
        (bin_dir / 'docker').write_text('#!/bin/sh\n'
            f'echo "$*" >> {record}\n'
            'if [ "$1" = images ] && [ "$2" = --all ]; then printf "sha256:%064d\\n" 0; fi\n'
            'exit 0\n')
        (bin_dir / 'docker').chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
        env.update(HOME=str(home), PATH=f'{bin_dir}:/usr/bin:/bin')
        cmd = [sys.executable, '-I', str(fx['repo'] / 'tools/install.py'), '--skip-system', '--skip-services']
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 1, self.out(r))  # missing synthetic host requalification helper
        calls = record.read_text().splitlines()
        self.assertNotIn('load', calls)

    def test_real_install_loads_the_docker_image_from_the_verified_file(self):
        home = Path(self.tmp) / 'home'
        image = it.blob('docker image tar', 50_000)
        fx = self.build('real', home=str(home), docker_image=image)
        home.mkdir()
        cache = home / '.cache/opencode-setup/packs'
        cache.mkdir(parents=True)
        shutil.copy2(fx['packs'] / 'pack-0.tar.zst', cache)
        bin_dir = Path(self.tmp) / 'bin'
        bin_dir.mkdir()
        record = Path(self.tmp) / 'docker-calls'
        (bin_dir / 'docker').write_text('#!/bin/sh\n'
                                       f'echo "$*" >> {record}\n'
                                       'case "$1" in load) sha256sum - | cut -d" " -f1 >> ' + f'{record}' + ';; esac\n'
                                       'exit 0\n')
        (bin_dir / 'docker').chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
        env.update(HOME=str(home), PATH=f'{bin_dir}:/usr/bin:/bin')
        cmd = [sys.executable, '-I', str(fx['repo'] / 'tools/install.py'), '--skip-system', '--skip-services']
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 1, self.out(r))  # the fixture has no tools/requalify-host.py to run
        problems = r.stdout.split('problems:')[1].split('\n')
        self.assertIn('requalify-host.py failed', problems[1])
        self.assertTrue(problems[2].startswith(('so that', '')) and 'refused' not in r.stdout)
        calls = record.read_text().splitlines()
        self.assertIn('load', calls)
        self.assertEqual(calls[calls.index('load') + 1], it.sha(image))  # docker read exactly the image bytes
        self.assertEqual((home / '.cache/opencode-setup/docker' / f'{it.sha(image)}.tar').read_bytes(), image)
        r = subprocess.run(cmd + ['--verify'], capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertEqual(it.temp_leftovers(home), [])


class HostileTarget(Base):
    def test_target_root_alias_and_ancestor_are_refused_before_install(self):
        alias = Path(self.tmp) / 'root-alias'
        alias.symlink_to(self.fx['outside'], target_is_directory=True)
        for target in (alias, alias / 'nested'):
            fx = dict(self.fx, target=target)
            r = self.install(fx=fx)
            self.assertEqual(r.returncode, EXIT_UNSAFE, self.out(r))
            self.assertOutsideUntouched()

    def test_symlinked_ancestor_is_refused_not_followed(self):
        t = self.fx['target']
        t.mkdir()
        (t / '.config').symlink_to(self.fx['outside'] / 'decoy-empty')
        r = self.install()
        self.assertEqual(r.returncode, EXIT_UNSAFE, self.out(r))
        self.assertIn('.config is a symlink', r.stdout)
        self.assertOutsideUntouched()

    def test_symlinked_state_ancestor_is_refused_before_locking(self):
        t = self.fx['target']
        t.mkdir()
        (t / '.local').symlink_to(self.fx['outside'] / 'decoy-empty')
        r = self.install()
        self.assertEqual(r.returncode, EXIT_UNSAFE, self.out(r))
        self.assertOutsideUntouched()

    def test_symlink_at_a_snapshot_directory_is_moved_aside(self):
        t = self.fx['target']
        t.mkdir()
        (t / 'app').symlink_to(self.fx['outside'] / 'decoy')
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertTrue((t / 'app').is_dir() and not (t / 'app').is_symlink())
        backups = [p for p in t.iterdir() if p.name.startswith('app.before-opencode-setup-')]
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].is_symlink())
        self.assertOutsideUntouched()
        self.assertInstalled()

    def test_planted_temporary_names_are_never_followed(self):
        t = self.fx['target']
        run = 'f1xedrun0000'
        for i, r in enumerate(sorted(self.fx['rows'], key=lambda r: (r['p'].count('/'), r['p']))):
            d = t / os.path.dirname(r['p'])
            d.mkdir(parents=True, exist_ok=True)
            (d / f'.opencode-setup-{run}-{i}.tmp').symlink_to(self.fx['outside'] / 'secret')
        res = it.run_scenario(self.fx, 'plain', extra={'run': run})
        self.assertEqual(res['exit'], 0, res['stdout'] + res['stderr'])
        self.assertOutsideUntouched()
        r = self.install('--verify')
        self.assertEqual(r.returncode, 0, self.out(r))

    def test_foreign_hardlink_with_other_content_is_refused(self):
        t = self.fx['target']
        (t / 'app').mkdir(parents=True)
        os.link(self.fx['outside'] / 'secret', t / 'app/README.md')
        ref = it.outside_state(self.fx['outside'])
        r = self.install()
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('refused app/README.md', r.stdout)
        self.assertOutsideUntouched(ref)
        self.assertEqual((t / 'app/README.md').stat().st_ino, (self.fx['outside'] / 'secret').stat().st_ino)

    def test_foreign_hardlink_with_snapshot_content_is_not_chmodded(self):
        t, secret = self.fx['target'], self.fx['outside'] / 'secret'
        secret.write_bytes(b'fixture readme\n')  # same bytes as the snapshot's app/README.md, mode 0600
        os.utime(secret, ns=(it.MT, it.MT))
        (t / 'app').mkdir(parents=True)
        os.link(secret, t / 'app/README.md')
        ref = it.outside_state(self.fx['outside'])
        r = self.install()
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('refused app/README.md', r.stdout)
        self.assertOutsideUntouched(ref)  # neither its mode nor its mtime changed

    def test_foreign_hardlink_already_matching_is_left_alone(self):
        t, secret = self.fx['target'], self.fx['outside'] / 'secret'
        secret.write_bytes(b'fixture readme\n')
        secret.chmod(0o644)
        os.utime(secret, ns=(it.MT + len('app/README.md'),) * 2)
        (t / 'app').mkdir(parents=True)
        os.link(secret, t / 'app/README.md')
        ref = it.outside_state(self.fx['outside'])
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertOutsideUntouched(ref)

    def test_dangling_secret_symlink_is_not_followed(self):
        t = self.fx['target']
        (t / '.config/opencode/secrets').mkdir(parents=True)
        (t / '.config/opencode/secrets/key').symlink_to(self.fx['outside'] / 'decoy-empty/key')
        r = self.install()
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('secret .config/opencode/secrets/key is a symlink', r.stdout)
        self.assertFalse((self.fx['outside'] / 'decoy-empty/key').exists())
        self.assertOutsideUntouched()

    def test_lock_or_journal_symlink_is_refused(self):
        for name in ('install.lock', 'install-journal.jsonl'):
            with self.subTest(name=name):
                t = self.fx['target']
                rmtree(t)
                (t / STATE).mkdir(parents=True)
                (t / STATE / name).symlink_to(self.fx['outside'] / 'secret')
                r = self.install()
                self.assertEqual(r.returncode, EXIT_UNSAFE, self.out(r))
                self.assertOutsideUntouched()

    def test_unsafe_or_conflicting_index_is_refused_before_writing(self):
        good = it.default_entries()
        f = {'t': 'f', 'm': 0o644, 'mt': it.MT, 'z': 1, 'h': it.sha(b'x'), 'k': 'pack'}
        cases = {
            'dotdot': {**f, 'p': 'app/../../escape'},
            'absolute': {**f, 'p': '/tmp/escape'},
            'empty component': {**f, 'p': 'app//x'},
            'setuid': {**f, 'p': 'app/suid', 'm': 0o4755},
            'state dir': {**f, 'p': f'{STATE}/install.lock'},
            'conflicting duplicate': {**f, 'p': 'app/README.md'},
            'file below a file': {**f, 'p': 'app/README.md/x'},
            'hard link to a directory': {**f, 't': 'h', 'p': 'app/h', 'l': 'app/lib'},
        }
        for name, row in cases.items():
            with self.subTest(case=name):
                rows, git, pack = [dict(r) for r in good[0]], dict(good[1]), dict(good[2])
                rows.append(row)
                fx = self.build(f'idx-{len(name)}-{name.replace(" ", "-")}', entries=(rows, git, pack))
                r = self.install(fx=fx)
                self.assertEqual(r.returncode, 1, self.out(r))
                self.assertIn('nothing was written', r.stderr + r.stdout)
                self.assertFalse(fx['target'].exists())


class Races(Base):
    """A concurrent process swaps a directory (or file) between the installer's check and its write."""

    def test_every_scenario_stops_without_writing_outside(self):
        for name in it.SCENARIOS:
            with self.subTest(scenario=name):
                if name == 'swap-dir-at-final-mode':
                    entries = it.default_entries(self.bulk)
                    next(r for r in entries[0] if r['p'] == 'app/lib/deep/er')['m'] = 0o755
                    self.fresh(entries=entries)  # require a real final chmod; unchanged directory mtimes stay intact
                else:
                    self.fresh()
                before = self.outside0
                res = it.run_scenario(self.fx, name)
                self.assertTrue(res['fired'], res)
                self.assertEqual(res['exit'], it.SCENARIOS[name].get('expect', EXIT_UNSAFE), res['stdout'] + res['stderr'])
                writes = it.outside_writes(self.fx, before, res)
                self.assertEqual(writes, [])
                self.assertEqual(it.temp_leftovers(self.fx['target']), [])
                if res['exit'] == EXIT_UNSAFE:
                    self.assertTrue(self.active_journal(), self.journal())
                else:  # finished, but the final verify saw the swapped directory
                    self.assertIn('unsafe path app/lib/deep/er/blob', res['stdout'])
                # once the attacker is gone, running again repairs the target (a planted symlink at a snapshot
                # entry is kept aside); a symlink planted at a secret's directory is never followed or moved: the
                # run reports it until it is removed
                after_attack = it.outside_state(self.fx['outside'])
                r = self.install()
                if name.startswith('swap-secret-dir'):
                    self.assertEqual(r.returncode, 1, self.out(r))
                    self.assertIn('secrets is a symlink or not a directory; refusing to follow it', r.stdout)
                    os.unlink(self.fx['target'] / '.config/opencode/secrets')
                    r = self.install()
                self.assertEqual(r.returncode, 0, self.out(r))
                self.assertInstalled()
                self.assertEqual(it.outside_state(self.fx['outside']), after_attack)


    def test_mode_fix_of_an_existing_file_cannot_be_redirected(self):
        """Re-run over an installed tree whose file has another mode; the file is swapped for a symlink to an
        outside file right before the mode is fixed. The fix goes to the inode that was hashed, never the link."""
        self.assertEqual(self.install().returncode, 0)
        (self.fx['target'] / 'app/README.md').chmod(0o600)
        ref = it.outside_state(self.fx['outside'])
        res = it.run_scenario(self.fx, 'swap-existing-before-chmod', extra={
            'kinds': ('rename',), 'exact': 'app/README.md', 'attack': 'file-to-symlink', 'file': 'app/README.md'})
        self.assertTrue(res['fired'], res)
        self.assertIn(res['exit'], (1, EXIT_UNSAFE), res['stdout'] + res['stderr'])
        self.assertEqual(it.outside_state(self.fx['outside']), ref)
        moved = self.fx['target'] / 'app/README.md.moved-by-attacker'
        self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o600)  # the old inode is never chmodded


class Concurrency(Base):
    def pause_install(self, kinds=('create',), nth=5, args=(), within=None):
        proc, spec = it.start_scenario(self.fx, 'pause', args, extra={'attack': 'pause', 'kinds': kinds, 'nth': nth,
                                                                      'within': within})
        self.assertTrue(it.wait_for(lambda: os.path.exists(spec['paused']), 60), 'installer never paused')
        return proc, spec

    def test_second_installer_is_refused_while_one_runs(self):
        proc, spec = self.pause_install()
        r = self.install()
        self.assertEqual(r.returncode, EXIT_LOCKED, self.out(r))
        self.assertIn('is running', r.stdout)
        it.release(spec)
        res = it.finish_scenario(proc, spec)
        self.assertEqual(res['exit'], 0, res['stdout'] + res['stderr'])
        self.assertInstalled()
        self.assertOutsideUntouched()

    def test_verify_is_refused_while_installing(self):
        proc, spec = self.pause_install()
        r = self.install('--verify')
        self.assertEqual(r.returncode, EXIT_LOCKED, self.out(r))
        self.assertIn('an install of', r.stdout)
        it.release(spec)
        self.assertEqual(it.finish_scenario(proc, spec)['exit'], 0)
        self.assertInstalled()

    def test_install_is_refused_while_verifying(self):
        self.install()
        proc, spec = self.pause_install(kinds=('open',), nth=3, args=('--verify',), within='app')
        r = self.install()
        self.assertEqual(r.returncode, EXIT_LOCKED, self.out(r))
        it.release(spec)
        self.assertEqual(it.finish_scenario(proc, spec)['exit'], 0)

    def test_verify_without_lock_file_still_excludes_installer(self):
        t = self.fx['target']
        (t / 'app').mkdir(parents=True)
        (t / 'app/README.md').write_bytes(b'fixture readme\n')
        proc, spec = self.pause_install(kinds=('open',), nth=1, args=('--verify',), within='app')
        try:
            r = self.install()
            self.assertEqual(r.returncode, EXIT_LOCKED, self.out(r))
        finally:
            it.release(spec)
            res = it.finish_scenario(proc, spec)
        self.assertEqual(res['exit'], 1, res['stdout'] + res['stderr'])  # the incomplete target fails verification

    def test_replacing_lock_file_does_not_split_target_lock(self):
        proc, spec = self.pause_install()
        try:
            lock = self.fx['target'] / STATE / 'install.lock'
            lock.rename(lock.with_suffix('.held'))
            lock.write_text('replacement\n')
            for args in ((), ('--verify',)):
                r = self.install(*args)
                self.assertEqual(r.returncode, EXIT_LOCKED, self.out(r))
        finally:
            it.release(spec)
            res = it.finish_scenario(proc, spec)
        self.assertEqual(res['exit'], 0, res['stdout'] + res['stderr'])
        self.assertInstalled()
        self.assertOutsideUntouched()

    def test_concurrent_installers_never_corrupt_the_target(self):
        for k in range(10 * STRESS):
            with self.subTest(round=k):
                fx = self.build(f'c{k}', bulk=150)
                procs = [subprocess.Popen(it.installer_cmd(fx), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          text=True, env=it.env_for(fx)) for _ in range(3)]
                codes = sorted(p.wait(timeout=300) for p in procs)
                for p in procs:
                    p.stdout.close()
                    p.stderr.close()
                self.assertIn(0, codes)
                self.assertTrue(set(codes) <= {0, EXIT_LOCKED}, codes)
                self.assertInstalled(fx)
                self.assertEqual([n for n in self.journal(fx) if 'interrupted' in n or n == 'install-journal.jsonl'], [])
                rmtree(fx['base'])


class Crash(Base):
    bulk = 40

    def kill_at(self, kinds, nth, args=()):
        res = it.run_scenario(self.fx, 'kill', args, extra={'attack': 'kill', 'kinds': kinds, 'nth': nth})
        return res

    def test_kill9_then_rerun_resumes(self):
        points = [(('mkdir',), 1), (('mkdir',), 6), (('create',), 1), (('create',), 9), (('create',), 30),
                  (('create',), 44), (('rename',), 1), (('rename',), 20), (('rename',), 45), (('link',), 1),
                  (('symlink',), 2), (('chmod',), 5), (('chmod',), 60), (('utime',), 3), (('utime',), 50)]
        for kinds, nth in points:
            with self.subTest(kinds=kinds, nth=nth):
                self.fresh()
                res = self.kill_at(kinds, nth)
                self.assertEqual(res['returncode'], -signal.SIGKILL, res)
                self.assertTrue(self.active_journal())
                r = self.install()
                self.assertEqual(r.returncode, 0, self.out(r))
                self.assertIn('resuming the install', r.stdout)
                self.assertInstalled()
                names = self.journal()
                self.assertEqual(len([n for n in names if n.endswith('-interrupted.jsonl')]), 1, names)
                self.assertEqual(len([n for n in names if n.endswith('-ok.jsonl')]), 1, names)
                self.assertOutsideUntouched()
                again = it.snapshot_tree(self.fx['target'])
                self.assertEqual(self.install().returncode, 0)
                self.assertEqual(it.snapshot_tree(self.fx['target']), again)  # retry is idempotent

    def prepopulate(self):
        """User data a rollback must restore exactly: a different file that will be moved aside, a matching file
        with another mode, a file where the snapshot has a directory, and an unrelated file."""
        t = self.fx['target']
        (t / 'app/bin').mkdir(parents=True)
        (t / 'app/README.md').write_bytes(b'user readme\n')
        (t / 'app/bin/tool').write_bytes(b'#!/bin/sh\necho fixture\n')
        (t / 'app/bin/tool').chmod(0o700)
        os.utime(t / 'app/bin/tool', ns=(5, 5))
        (t / 'app/lib').write_bytes(b'user file in the way\n')
        (t / 'mine.txt').write_bytes(b'unrelated\n')
        return {k: v + (os.lstat(t / k).st_mtime_ns if v[0] != 'd' else 0,)
                for k, v in it.snapshot_tree(t).items()}

    def state(self):
        """Like prepopulate(); the installer's own state directory and its parents (.local, .local/state) stay."""
        t = self.fx['target']
        return {k: v + (os.lstat(t / k).st_mtime_ns if v[0] != 'd' else 0,) for k, v in it.snapshot_tree(t).items()
                if k not in ('.local', '.local/state')}

    def test_kill9_then_rollback_restores_the_previous_state(self):
        points = [(('mkdir',), 2), (('create',), 1), (('create',), 12), (('create',), 40), (('rename',), 1),
                  (('rename',), 3), (('rename',), 25), (('link',), 1), (('symlink',), 1), (('chmod',), 40),
                  (('utime',), 2), (('utime',), 45)]
        for kinds, nth in points:
            with self.subTest(kinds=kinds, nth=nth):
                self.fresh()
                before = self.prepopulate()
                res = self.kill_at(kinds, nth)
                self.assertEqual(res['returncode'], -signal.SIGKILL, res)
                r = self.install('--rollback')
                self.assertEqual(r.returncode, 0, self.out(r))
                self.assertEqual(self.state(), before)
                self.assertFalse(self.active_journal())
                self.assertEqual(len([n for n in self.journal() if n.endswith('-rolledback.jsonl')]), 1)
                self.assertOutsideUntouched()
                r = self.install()  # and installing afterwards still works
                self.assertEqual(r.returncode, 0, self.out(r))
                self.assertInstalled()

    def test_kill9_during_rollback_then_rollback_again(self):
        before = self.prepopulate()
        self.assertEqual(self.kill_at(('create',), 30)['returncode'], -signal.SIGKILL)
        res = it.run_scenario(self.fx, 'kill', ('--rollback',), extra={'attack': 'kill', 'kinds': ('rename',), 'nth': 2})
        self.assertEqual(res['returncode'], -signal.SIGKILL, res)
        r = self.install('--rollback')
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertEqual(self.state(), before)

    def test_injected_write_failure_then_retry(self):
        for nth in (1, 7, 33):
            with self.subTest(nth=nth):
                self.fresh()
                res = it.run_scenario(self.fx, 'enospc', extra={'attack': 'enospc', 'kinds': ('create',), 'nth': nth})
                self.assertTrue(res['fired'])
                self.assertNotEqual(res['exit'], 0, res)
                self.assertIn('No space left on device', (res['message'] or '') + res['stdout'] + res['stderr'])
                self.assertNotIn('Traceback', res['stderr'])
                self.assertEqual(it.temp_leftovers(self.fx['target']), [])
                self.assertTrue(self.active_journal())
                r = self.install()
                self.assertEqual(r.returncode, 0, self.out(r))
                self.assertInstalled()
                self.assertOutsideUntouched()

    def test_corrupt_pack_member_stops_then_retry_with_good_pack(self):
        pack = self.fx['packs'] / 'pack-0.tar.zst'
        good = pack.read_bytes()
        raw = subprocess.run(['zstd', '-dc'], input=good, stdout=subprocess.PIPE, check=True).stdout
        data = it.blob('blob', 70_000)
        i = raw.index(data)
        bad_raw = raw[:i] + bytes([data[0] ^ 1]) + raw[i + 1:]      # one flipped bit in one blob
        bad = subprocess.run(['zstd', '-q', '-c'], input=bad_raw, stdout=subprocess.PIPE, check=True).stdout
        meta_path = self.fx['repo'] / 'manifest/packs.json'
        meta = json.loads(meta_path.read_text())
        good_meta = json.loads(json.dumps(meta))
        meta['packs'][0].update(size=len(bad), sha256=it.sha(bad))   # the pack itself checks out; the member not
        meta_path.write_text(json.dumps(meta))
        pack.write_bytes(bad)
        r = self.install()
        self.assertEqual(r.returncode, 1, self.out(r))
        self.assertIn('content mismatch for app/lib/deep/er/blob', r.stdout + r.stderr)
        self.assertFalse((self.fx['target'] / 'app/lib/deep/er/blob').exists())
        self.assertEqual(it.temp_leftovers(self.fx['target']), [])
        self.assertTrue(self.active_journal())
        pack.write_bytes(good)
        meta_path.write_text(json.dumps(good_meta))
        r = self.install()
        self.assertEqual(r.returncode, 0, self.out(r))
        self.assertInstalled()


class Stress(Base):
    bulk = 200

    def test_attacker_process_swapping_a_directory(self):
        """A separate process keeps swapping app/lib for a symlink to outside/decoy and back while installers run."""
        script = r'''
import os, random, sys, time
victim, decoy, stop = sys.argv[1], sys.argv[2], sys.argv[3]
moved = victim + '.attacker-hold'
n = 0
while not os.path.exists(stop):
    try:
        if os.path.isdir(victim) and not os.path.islink(victim):
            os.rename(victim, moved); os.symlink(decoy, victim); n += 1
            time.sleep(random.random() / 2000)
            os.unlink(victim); os.rename(moved, victim)
    except OSError:
        pass
    time.sleep(random.random() / 2000)
print(n)
'''
        outcomes = []
        for k in range(10 * STRESS):
            fx = self.build(f's{k}', bulk=self.bulk)
            it.prepare_outside(fx['outside'])
            ref = it.outside_state(fx['outside'])
            (fx['target'] / 'app/lib').mkdir(parents=True)
            stop = fx['base'] / 'stop'
            attacker = subprocess.Popen([sys.executable, '-I', '-c', script, str(fx['target'] / 'app/lib'),
                                         str(fx['outside'] / 'decoy'), str(stop)], stdout=subprocess.PIPE, text=True)
            r = self.install(fx=fx)
            stop.write_text('stop')
            swaps = int(attacker.communicate(timeout=60)[0] or 0)
            outcomes.append((r.returncode, swaps))
            self.assertIn(r.returncode, (0, 1, EXIT_UNSAFE), self.out(r))
            self.assertEqual(it.outside_state(fx['outside']), ref, f'round {k}: {self.out(r)}')
            self.assertNotIn('Traceback', r.stderr, self.out(r))
            hold, lib = fx['target'] / 'app/lib.attacker-hold', fx['target'] / 'app/lib'
            if hold.exists() and lib.is_symlink():  # the attacker stopped mid-swap: put the directory back
                os.unlink(lib)
                os.rename(hold, lib)
            r = self.install(fx=fx)
            self.assertEqual(r.returncode, 0, self.out(r))
            self.assertInstalled(fx)
            self.assertEqual(it.outside_state(fx['outside']), ref)
            rmtree(fx['base'])
        print(f'\nattacker rounds (exit, swaps): {outcomes}', file=sys.stderr)

    def test_random_kill9_then_resume(self):
        for k in range(10 * STRESS):
            fx = self.build(f'k{k}', bulk=self.bulk)
            p = subprocess.Popen(it.installer_cmd(fx), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=it.env_for(fx))
            time.sleep(random.uniform(0.05, 0.6))
            p.kill()
            p.wait()
            r = self.install(fx=fx)
            self.assertEqual(r.returncode, 0, self.out(r))
            self.assertInstalled(fx)
            rmtree(fx['base'])


if __name__ == '__main__':
    unittest.main()


class RecoveryEdges(Base):
    def test_metadata_hardlink_replacement_resumes_after_partial_failure(self):
        self.install()
        (self.fx['target']/'app/lib/data.bin').chmod(0o600)
        res = it.run_scenario(self.fx, 'metadata-enospc', extra={
            'attack': 'enospc', 'kinds': ('create',), 'nth': 1, 'within': 'app/lib'})
        self.assertTrue(res['fired'], res)
        self.assertNotEqual(res['exit'], 0)
        resumed = self.install()
        self.assertEqual(resumed.returncode, 0, self.out(resumed))
        self.assertInstalled()
        self.assertEqual((self.fx['target']/'app/lib/data.bin').stat().st_ino,
                         (self.fx['target']/'app/lib/hard.bin').stat().st_ino)
