"""doctor on a workspace with a large archive: short, quick, and nothing it used to find is lost. Disposable roots only."""
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import control
from control import BRIEF_PATHS, BRIEF_PLACES, Conflict, Controller, finding_paths, regular_bytes
from files import CATEGORIES, doctor_numbers, printable
import handoff

CLI = Path(__file__).with_name('files.py')


def unregistered_one_by_one(root, state):
    """The rule until release 3c7c47d5807af430, one path at a time: everything it named must still be reported."""
    known = {r['canonical_path'] for r in state['artifacts'].values()}
    containers = [Path(r['canonical_path']) for r in state['artifacts'].values() if r['kind'] == 'legacy-report']
    found = set()
    for namespace in ('archive', 'quarantine'):
        folder = root / namespace
        for path in folder.rglob('*') if folder.exists() else []:
            if path.is_dir() and not path.is_symlink():
                continue
            if str(path) not in known and not any(path.is_relative_to(p) for p in containers):
                found.add(str(path))
    return found


def below(folder):
    """Every file or link below a folder, links not followed."""
    return {os.path.join(here, name) for here, dirs, names in os.walk(folder)
            for name in names + [d for d in dirs if os.path.islink(os.path.join(here, d))]}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='oc-doctor-'); self.home = Path(self.temp.name)
        (self.home / '.opencode-disposable-fixture').touch()
        self.root = self.home / 'opencode'; self.c = Controller(self.root)
        self.package = Path(self.c.package_new('fixture', session='ses_fixture')['directory'])

    def tearDown(self):
        self.temp.cleanup()

    def put(self, relative, text='x'):
        path = self.root / relative; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text)
        return path

    def publish(self, name='a.txt', package=None):
        package = package or self.package
        source = package / 'tmp' / name; source.write_text('original ' + name)
        return self.c.register(str(package / 'evidence' / name), source=str(source))['artifacts'][0]

    def closed_package(self, slug, registered=0, extra=0, missing=0):
        package = Path(self.c.package_new(slug, session='ses_' + slug)['directory'])
        for i in range(registered + missing):
            self.publish(f'{i}.txt', package)
        self.c.package_finish(package, 'complete')
        for i in range(missing):
            (package / 'evidence' / f'{i}.txt').unlink()
        for i in range(extra):
            (package / 'logs' / f'added {i}.log').write_text('after it was closed')
        return package

    def cli(self, *args, env=None, **more):
        return subprocess.run([sys.executable, '-B', str(CLI), '--home', str(self.home), *args], stdin=subprocess.DEVNULL, timeout=60,
                              env={**os.environ, 'OPENCODE_FILES_BOUND_HOME': str(self.home), **(env or {})}, **({'capture_output': True, 'text': True} | more))

    def found(self, report, code):
        return [i for i in report['issues'] if i['code'] == code]

    def files(self):
        """Every path under the home with what it holds and when it was written: a read-only check leaves this as it is."""
        out = {}
        for path in sorted(self.home.rglob('*')):
            st = path.lstat()
            out[str(path)] = (st.st_mode, st.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else None)
        return out


class Ticking:
    """A clock that moves one second every time it is read."""
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 1; return self.now


class ArchiveTests(Fixture):
    def test_a_folder_nobody_registered_is_one_finding_with_its_count(self):
        for i in range(60):
            self.put(f'archive/2026-11-16-home-tidy/project-{i % 4}/deep/{i % 7}/file-{i}.txt')
        (self.root / 'archive/2026-11-16-home-tidy/link').symlink_to(self.home)
        (self.root / 'archive/2026-11-16-home-tidy/empty/inside').mkdir(parents=True)
        loose = self.put('archive/loose.txt')
        report = self.c.doctor()
        trees = self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')
        self.assertEqual([t['message'] for t in trees], [str(self.root / 'archive/2026-11-16-home-tidy')])
        self.assertEqual((trees[0]['files'], trees[0]['counted'], trees[0]['unreadable_folders'], trees[0]['severity']), (61, 'all', 0, 'critical'))
        self.assertEqual(trees[0]['folders'], sum(1 for p in (self.root / 'archive/2026-11-16-home-tidy').rglob('*') if p.is_dir() and not p.is_symlink()))
        self.assertEqual([i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_FILE')], [str(loose)])
        self.assertEqual((report['status'], report['critical']), ('FAIL', 2))
        self.assertEqual(report['codes'], {'UNREGISTERED_LIFECYCLE_FILE': 1, 'UNREGISTERED_LIFECYCLE_TREE': 1})

    def test_a_file_beside_a_registered_object_is_still_named_by_itself(self):
        row = self.publish(); self.c.mutate('archive', row['artifact_id'], row['revision'])
        home = self.root / 'archive/managed' / row['artifact_id']
        beside = self.put(f'archive/managed/{row["artifact_id"]}/beside.txt')
        stray = self.put('archive/managed/art_unknown/stray.txt')
        held = self.publish('b.txt'); self.c.mutate('quarantine', held['artifact_id'], held['revision'])
        quarantined = self.put(f'quarantine/{held["artifact_id"]}/second')
        report = self.c.doctor()
        self.assertEqual({i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_FILE')}, {str(beside), str(quarantined)})
        self.assertEqual([i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')], [str(stray.parent)])
        self.assertTrue((home / 'a.txt').exists())

    def test_the_archives_own_namespaces_are_never_one_folder(self):
        """Registering such a folder as one reference would cover whatever the controller files there later."""
        for name in ('managed', *CATEGORIES):
            self.put(f'archive/{name}/loose.txt'); self.put(f'archive/{name}/inner/file.txt')
        report = self.c.doctor()
        self.assertEqual({i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')}, {str(self.root / f'archive/{name}/inner') for name in ('managed', *CATEGORIES)})
        self.assertEqual({i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_FILE')}, {str(self.root / f'archive/{name}/loose.txt') for name in ('managed', *CATEGORIES)})

    def test_a_registered_object_inside_splits_the_folder_around_it(self):
        for name in ('a/one', 'a/two', 'b/three', 'b/c/four', 'b/c/five'):
            self.put('archive/tidy/' + name)
        self.c.register(str(self.root / 'archive/tidy/b/c/four'), 'historical-archive', 'archive')
        report = self.c.doctor()
        self.assertEqual([i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')], [str(self.root / 'archive/tidy/a')])
        self.assertEqual({i['message'] for i in self.found(report, 'UNREGISTERED_LIFECYCLE_FILE')},
                         {str(self.root / 'archive/tidy/b/three'), str(self.root / 'archive/tidy/b/c/five')})

    def test_a_folder_registered_as_one_reference_settles_it_and_can_be_retired_later(self):
        for i in range(5):
            self.put(f'archive/tidy/{i}/file')
        tree = self.root / 'archive/tidy'
        self.assertEqual(self.cli('doctor', '--json').returncode, 2)
        # Exactly what the finding says.
        action = self.found(self.c.doctor(), 'UNREGISTERED_LIFECYCLE_TREE')[0]['next_action']
        self.assertIn('register PATH --kind legacy-report --class external', action)
        ran = self.cli('register', str(tree), '--kind', 'legacy-report', '--class', 'external')
        self.assertEqual(ran.returncode, 0, ran.stderr)
        row = json.loads(ran.stdout)['artifacts'][0]
        self.assertEqual((row['observe_only'], row['state']), (True, 'archived'))
        listed = []; scandir = os.scandir
        def watched(path='.'):
            listed.append(os.fspath(path)); return scandir(path)
        with patch.object(control.os, 'scandir', watched):
            report = self.c.doctor()
        self.assertEqual((report['status'], report['critical']), ('PASS', 0))
        self.assertFalse([p for p in listed if isinstance(p, str) and p.startswith(str(tree))])
        self.assertIn({'code': 'OBSERVE_ONLY', 'artifact_id': row['artifact_id'], 'path': str(tree)}, report['info'])
        self.assertEqual(len(list(tree.rglob('file'))), 5)
        with self.assertRaisesRegex(Conflict, 'observe-only'):
            self.c.mutate('quarantine', row['artifact_id'], row['revision'])
        # When its owner removes the folder the reference can be retired, as one outside the archive can.
        shutil.rmtree(tree)
        self.assertEqual(self.c.doctor()['codes'], {'MISSING_ARTIFACT': 1})
        retired = self.c.retire_reference(row['artifact_id'], row['revision'], 'the owner removed it')['artifacts'][0]
        self.assertEqual((self.c.doctor()['status'], self.c.doctor()['info_codes']), ('PASS', {'RETIRED_REFERENCE': 1}))
        tree.mkdir()
        self.c.require_reference(row['artifact_id'], retired['revision'], 'it is back')
        self.assertEqual(self.c.doctor()['info_codes']['OBSERVE_ONLY'], 1)

    def test_empty_folders_and_links_to_folders(self):
        (self.root / 'archive/empty/inner').mkdir(parents=True)
        outside = self.home / 'outside'; outside.mkdir(); (outside / 'private').write_text('not listed')
        (self.root / 'archive/elsewhere').symlink_to(outside, target_is_directory=True)
        for asked in ({}, {'count_seconds': 0}, {'count_seconds': None}, {'codes': ['MISSING_ARTIFACT']}):
            report = self.c.doctor(**asked)
            self.assertNotIn('UNREGISTERED_LIFECYCLE_TREE', report['codes'], asked)
            self.assertEqual(report['critical'], 1)
        self.assertEqual([i['message'] for i in self.found(self.c.doctor(), 'UNREGISTERED_LIFECYCLE_FILE')], [str(self.root / 'archive/elsewhere')])

    def test_a_folder_is_never_left_out_however_little_is_counted(self):
        for name in ('one', 'two'):
            for i in range(30):
                self.put(f'archive/{name}/{i}/file')
        trees = self.found(self.c.doctor(count_seconds=0), 'UNREGISTERED_LIFECYCLE_TREE')
        self.assertEqual([t['message'] for t in trees], [str(self.root / 'archive/one'), str(self.root / 'archive/two')])
        for tree in trees:
            self.assertEqual((tree['counted'], tree['files']), ('at least', 1))
        for tree in self.found(self.c.doctor(count_seconds=None), 'UNREGISTERED_LIFECYCLE_TREE'):
            self.assertEqual((tree['files'], tree['counted']), (30, 'all'))

    def test_the_time_for_counting_is_for_all_folders_together(self):
        for name in ('a', 'b', 'c'):
            for i in range(40):
                self.put(f'archive/{name}/{i}/file')
        with patch.object(control.time, 'monotonic', Ticking()):
            _, folders, _ = self.c.unregistered_lifecycle(self.c.read(), seconds=10)
        self.assertEqual([Path(path).name for path, _ in folders], ['a', 'b', 'c'])
        self.assertEqual([count['counted'] for _, count in folders], ['at least'] * 3)
        self.assertTrue(2 <= max(count['files'] for _, count in folders) <= 10)
        self.assertEqual(sorted(count['files'] for _, count in folders)[:2], [1, 1])
        self.assertTrue(1 <= inspect.signature(Controller.doctor).parameters['count_seconds'].default <= 30)

    def test_a_flat_folder_is_not_counted_past_the_time(self):
        folder = self.root / 'archive/flat'; folder.mkdir(parents=True)
        for i in range(9000):
            (folder / str(i)).touch()
        tree, = self.found(self.c.doctor(count_seconds=0), 'UNREGISTERED_LIFECYCLE_TREE')
        self.assertEqual((tree['files'], tree['counted']), (4096, 'at least'))
        tree, = self.found(self.c.doctor(), 'UNREGISTERED_LIFECYCLE_TREE')
        self.assertEqual((tree['files'], tree['counted']), (9000, 'all'))

    def test_a_folder_without_a_first_file_is_not_searched_for_good(self):
        for i in range(60):
            (self.root / f'archive/hollow/{i}').mkdir(parents=True)
        with patch.object(control.time, 'monotonic', Ticking()):
            count = Controller.count_tree(str(self.root / 'archive/hollow'), 1001)
            _, folders, unreadable = self.c.unregistered_lifecycle(self.c.read(), seconds=0)
        self.assertEqual((count['files'], count['counted']), (0, 'at least'))
        # What was not looked through is reported, not taken for empty.
        self.assertEqual(([Path(path).name for path, _ in folders], unreadable), (['hollow'], []))
        self.assertEqual(self.c.doctor()['codes'], {})

    def test_only_folders_that_are_listed_are_counted(self):
        for name in ('one', 'two', 'two-more'):
            for i in range(30):
                self.put(f'archive/{name}/{i}/file')
        counts = {}; count = Controller.count_tree
        def counted(top, deadline=None):
            counts[Path(top).name] = count(top, deadline); return dict(counts[Path(top).name])
        for asked, whole in (({}, {'one', 'two', 'two-more'}), ({'codes': ['UNREGISTERED_LIFECYCLE_TREE']}, {'one', 'two', 'two-more'}), ({'under': self.root}, {'one', 'two', 'two-more'}),
                             ({'under': self.root / 'archive/two'}, {'two'}), ({'codes': ['MISSING_ARTIFACT']}, set()), ({'under': self.package}, set()),
                             ({'codes': ['MISSING_ARTIFACT'], 'under': self.root}, set())):
            counts.clear()
            with patch.object(Controller, 'count_tree', staticmethod(counted)):
                report = self.c.doctor(count_seconds=None, **asked)
            self.assertEqual({name for name, c in counts.items() if c['counted'] == 'all'}, whole, asked)
            self.assertEqual((report['critical'], report['codes']), (3, {'UNREGISTERED_LIFECYCLE_TREE': 3}), asked)
            self.assertEqual({Path(i['message']).name for i in report['issues']}, whole, asked)

    @unittest.skipIf(os.geteuid() == 0, 'root can list every folder')
    def test_folders_that_cannot_be_listed_are_said_not_skipped(self):
        for name in ('tidy/open/file', 'tidy/closed/file', 'sealed/file', 'hollow/inner/shut/file', 'managed/art_x/file'):
            self.put('archive/' + name)
        closed = [self.root / 'archive' / name for name in ('tidy/closed', 'sealed', 'hollow/inner/shut')]
        shut = [self.package / 'evidence/shut', self.package / 'logs/names-only']
        for folder in shut:
            folder.mkdir(); (folder / 'file').write_text('x')
        for folder in closed + shut[:1]:
            folder.chmod(0)
        shut[1].chmod(0o444)
        try:
            report = self.c.doctor()
        finally:
            for folder in closed + shut:
                folder.chmod(0o755)
        tree = {t['message']: t for t in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')}
        self.assertEqual((tree[str(self.root / 'archive/tidy')]['files'], tree[str(self.root / 'archive/tidy')]['unreadable_folders']), (1, 1))
        # The folder that cannot be listed is the one that is named, not the one above it.
        unreadable = self.found(report, 'UNREADABLE_FOLDER')
        self.assertEqual({u['message'] for u in unreadable}, {str(closed[1]), str(closed[2]), str(shut[0]), str(shut[1])})
        self.assertEqual({u['severity'] for u in unreadable}, {'warning'})
        self.assertEqual((report['critical'], report['warning']), (2, 4))
        # On the way to a registered object it is named too, beside what is said about the object itself.
        row = self.publish(); self.c.mutate('archive', row['artifact_id'], row['revision'])
        leading = self.root / 'archive/managed'; leading.chmod(0)
        try:
            report = self.c.doctor()
        finally:
            leading.chmod(0o755)
        self.assertIn(str(leading), [u['message'] for u in self.found(report, 'UNREADABLE_FOLDER')])
        invalid, = self.found(report, 'PATH_INVALID')
        self.assertEqual((invalid['path'], invalid['artifact_id']), (str(leading / row['artifact_id'] / 'a.txt'), row['artifact_id']))

    def test_every_path_the_old_rule_named_is_still_reported(self):
        """Random trees, random registrations: the files named and the files in the folders named are the same set."""
        rng = random.Random(20261124); names = ['d0', 'd1', 'd2', 'd3', 'managed', 'records', 'new\nline']
        for case in range(200):
            with tempfile.TemporaryDirectory(prefix='oc-doctor-walk-') as temp:
                root = Path(temp) / 'opencode'; paths = []
                for namespace in ('archive', 'quarantine'):
                    folders = [root / namespace]
                    if rng.random() < 0.1:
                        continue
                    folders[0].mkdir(parents=True)
                    for _ in range(rng.randrange(0, 14)):
                        parent = rng.choice(folders); path = parent / rng.choice(names)
                        if not path.exists():
                            path.mkdir(); folders.append(path)
                    for _ in range(rng.randrange(0, 18)):
                        path = rng.choice(folders) / ('f' + str(rng.randrange(9))); kind = rng.random()
                        if os.path.lexists(path):
                            continue
                        if kind < 0.75:
                            path.write_text('x')
                        elif kind < 0.85:
                            path.symlink_to(rng.choice(folders), target_is_directory=True)
                        elif kind < 0.95:
                            path.symlink_to('nowhere')
                        else:
                            os.mkfifo(path)
                        paths.append(path)
                    paths += folders
                rows = {}
                for path in rng.sample(paths, min(len(paths), rng.randrange(0, 5))):
                    rows[str(path)] = {'canonical_path': str(path), 'kind': rng.choice(['file', 'directory', 'legacy-report'])}
                if rng.random() < 0.1:
                    rows['gone'] = {'canonical_path': str(root / 'archive/d1/gone/away'), 'kind': 'file'}
                if rng.random() < 0.03:
                    rows['above'] = {'canonical_path': str(root), 'kind': 'legacy-report'}
                state = {'artifacts': rows}
                files, folders, unreadable = Controller(root).unregistered_lifecycle(state)
                reported = set(files); self.assertEqual(len(files), len(reported))
                for folder, count in folders:
                    inside = below(folder)
                    self.assertEqual((count['files'], count['counted']), (len(inside), 'all'), (case, folder))
                    self.assertFalse(inside & {r['canonical_path'] for r in rows.values()}, (case, folder))
                    self.assertFalse(inside & reported, (case, folder))
                    reported |= inside
                self.assertEqual(reported, unregistered_one_by_one(root, state), case)
                self.assertEqual(unreadable, [], case)


class CodeTests(Fixture):
    """Each thing doctor found before it became quick, with the severity it had. test_control.py has the rest."""
    def codes(self):
        report = self.c.doctor()
        for finding in report['issues']:
            self.assertEqual(finding['severity'], 'warning' if finding['code'] in ('PENDING_COLLECTION', 'UNREADABLE_FOLDER', 'CHANGED_DURING_CHECK') else 'critical', finding)
            self.assertTrue({'severity', 'code', 'message', 'next_action'} <= set(finding))
        self.assertEqual(report['status'], 'FAIL' if report['critical'] else 'PASS')
        self.assertEqual(report['critical'], len([i for i in report['issues'] if i['severity'] == 'critical']))
        self.assertEqual(report['warning'], len([i for i in report['issues'] if i['severity'] == 'warning']))
        self.assertEqual(sum(report['codes'].values()), len(report['issues']))
        self.assertEqual(sum(report['info_codes'].values()), len(report['info']))
        return report['codes']

    def test_package_views(self):
        view = self.package / 'task.json'; value = json.loads(view.read_text())
        for changed in ({**value, 'state': 'complete'}, {**value, 'deliverables': ['by-hand.md']}, {key: fact for key, fact in value.items() if key != 'slug'}, {}, []):
            view.write_text(json.dumps(changed)); self.assertEqual(self.codes(), {'PACKAGE_VIEW_STALE': 1}, changed)
        # It says at which operation it was written; it is right until the package changes, not until anything does.
        view.write_text(json.dumps(value)); (self.package / 'evidence/later.txt').write_text('x'); self.c.register(str(self.package / 'evidence/later.txt'), 'evidence', 'generated')
        self.assertLess(json.loads(view.read_text())['source']['sequence'], self.c.read()['source']['sequence']); self.assertEqual(self.codes(), {})
        for broken in ('{', ''):
            view.write_text(broken); self.assertEqual(self.codes(), {'PACKAGE_VIEW_MISSING': 1})
        view.unlink(); self.assertEqual(self.codes(), {'PACKAGE_VIEW_MISSING': 1})

    def test_broken_link_plan_of_a_complete_package_missing_and_changed(self):
        row = self.publish(); other = self.publish('b.txt')
        self.c.link(row['artifact_id'], str(self.package / 'deliverables/link'))
        (self.package / 'plans/active').mkdir(parents=True); (self.package / 'plans/active/plan.md').write_text('# plan')
        self.c.package_finish(self.package, 'complete'); self.assertEqual(self.codes(), {'COMPLETED_PACKAGE_ACTIVE_PLAN': 1})
        Path(row['canonical_path']).unlink(); Path(other['canonical_path']).write_text('changed')
        self.assertEqual(self.codes(), {'COMPLETED_PACKAGE_ACTIVE_PLAN': 1, 'MISSING_ARTIFACT': 1, 'BROKEN_SYMLINK': 1, 'HASH_MISMATCH': 1})

    def test_unknown_work_entry_and_files_of_active_and_closed_packages(self):
        # a package deeper down makes its own folder known, and only that one
        nested = self.root / 'work/2026/old'; (nested / 'evidence').mkdir(parents=True)
        (nested / 'task.json').write_text(json.dumps({'schema': 'opencode.task/v1', 'state': 'partial'})); self.c.migrate(True)
        self.assertEqual(self.codes(), {})
        self.closed_package('closed', extra=2); (self.package / 'logs/open.log').write_text('x'); (nested / 'logs').mkdir(); (nested / 'logs/late.log').write_text('x')
        (self.root / 'work/by-hand').mkdir(); (self.root / 'work/loose.txt').write_text('x')
        self.assertEqual({i['message'] for i in self.found(self.c.doctor(), 'UNKNOWN_WORK_ENTRY')}, {str(self.root / 'work/by-hand'), str(self.root / 'work/loose.txt')})
        self.assertEqual(self.codes(), {'UNKNOWN_WORK_ENTRY': 2, 'UNREGISTERED_DURABLE_FILE': 3, 'PENDING_COLLECTION': 1})
        # each package's own files: its own state decides, and the view of the one deeper down is checked too
        self.assertEqual([Path(i['message']).name for i in self.c.doctor(under=nested)['issues']], ['late.log'])
        (nested / 'task.json').unlink(); self.assertEqual(self.codes()['PACKAGE_VIEW_MISSING'], 1)

    def test_what_counts_as_a_package_file(self):
        inside = self.package / 'evidence'; outside = self.home / 'outside'; outside.mkdir(); (outside / 'private').write_text('x')
        for name in ('plain', 'deep/er/plain', '.git/config', 'deep/.git', '__pycache__/x.pyc', 'deep/__pycache__/x.pyc', '.hidden'):
            (inside / name).parent.mkdir(parents=True, exist_ok=True); (inside / name).write_text('x')
        (inside / 'link').symlink_to('plain'); (inside / 'folder-link').symlink_to(outside, target_is_directory=True)
        (inside / 'loop').symlink_to(inside, target_is_directory=True); os.mkfifo(inside / 'pipe')
        named = {i['message'] for i in self.found(self.c.doctor(), 'PENDING_COLLECTION')}
        self.assertEqual(named, {str(inside / name) for name in ('plain', 'deep/er/plain', '.hidden')})
        # The rule until 3c7c47d5807af430, word for word.
        self.assertEqual(named, {str(path) for path in inside.rglob('*') if path.is_file() and not path.is_symlink() and '.git' not in path.parts and '__pycache__' not in path.parts})

    def test_a_pending_operation_says_what_it_is_and_since_when(self):
        target = str(self.package / 'evidence/native.txt')
        self.c.native_prepare([target], {}, 'op_waiting', {'session_id': 'ses_x', 'tool_call_id': 'call_x', 'agent': 'build'})
        finding, = self.found(self.c.doctor(brief=True), 'PENDING_OPERATION')
        self.assertEqual((finding['operation_id'], finding['operation'], finding['paths']), ('op_waiting', 'native.write', [target]))
        self.assertRegex(finding['since'], r'^20\d\d-\d\d-\d\dT')
        # It concerns the package its file is in.
        self.assertEqual([i['code'] for i in self.c.doctor(under=self.package)['issues']], ['PENDING_OPERATION'])
        self.assertEqual(self.codes(), {'PENDING_OPERATION': 1})
        self.c.native_finish('op_waiting', False); self.assertEqual(self.codes(), {})


class ReportTests(Fixture):
    def test_short_report_folds_and_every_number_adds_up(self):
        packages = [self.closed_package(f'job-{i:02}', missing=1, extra=40 + i) for i in range(15)]
        alone = self.closed_package('alone', registered=1)
        row = next(r for r in self.c.read()['artifacts'].values() if r['canonical_path'] == str(alone / 'evidence/0.txt'))
        (alone / 'evidence/0.txt').write_text('changed')
        full, brief = self.c.doctor(), self.c.doctor(brief=True)
        for key in ('status', 'critical', 'warning', 'codes', 'checks', 'artifacts', 'task_authority', 'info_codes'):
            self.assertEqual(full[key], brief[key], key)
        for code, number in full['codes'].items():
            self.assertEqual(sum(i.get('count', 1) for i in self.found(brief, code)), number, code)
            self.assertLessEqual(len(self.found(brief, code)), BRIEF_PLACES['critical'])
        self.assertEqual(sum(i['count'] for i in brief['info']), len(full['info']))
        # One finding of a code is said in full, with its exact way out.
        self.assertEqual(self.found(brief, 'HASH_MISMATCH'), self.found(full, 'HASH_MISMATCH'))
        self.assertIn(f"opencode-files accept {row['artifact_id']}", self.found(brief, 'HASH_MISMATCH')[0]['next_action'])
        # Places: the largest by name, the rest as one entry that still counts.
        added = self.found(brief, 'UNREGISTERED_DURABLE_FILE')
        self.assertEqual(added[0]['message'], str(packages[-1])); self.assertEqual(added[0]['count'], 54)
        self.assertEqual(len(added[0]['examples']), BRIEF_PATHS)
        self.assertTrue(all((packages[-1] / name).is_file() for name in added[0]['examples']))
        self.assertEqual((added[-1]['message'], added[-1]['places'], added[-1]['list_count']), ('4 more places', 4, full['codes']['UNREGISTERED_DURABLE_FILE']))
        self.assertLess(len(json.dumps(brief, indent=2)), 30000)

    def test_few_findings_of_a_code_stay_as_they_are(self):
        loose = [str(self.put(f'archive/loose-{i}.txt')) for i in range(BRIEF_PLACES['critical'])]
        full, brief = self.c.doctor(), self.c.doctor(brief=True)
        self.assertEqual(brief['issues'], full['issues']); self.assertEqual([i['message'] for i in brief['issues']], sorted(loose))
        self.put('archive/one-more.txt')
        entry, = self.c.doctor(brief=True)['issues']
        self.assertEqual((entry['message'], entry['count']), (str(self.root / 'archive'), len(loose) + 1))

    def test_many_folders_keep_their_file_counts_when_folded(self):
        for i in range(13):
            for j in range(i + 1):
                self.put(f'archive/tree-{i:02}/{j}')
        entry, = self.c.doctor(brief=True)['issues']
        self.assertEqual((entry['count'], entry['files'], entry['counted'], entry['unreadable_folders']), (13, 91, 'all', 0))
        self.assertIn(' (13: tree-00, tree-01, tree-02, tree-03, tree-04, …; 91 files) — ', self.cli('doctor').stdout)
        with patch.object(control, 'COUNT_SECONDS', 0):
            entry, = self.c.doctor(brief=True, count_seconds=0)['issues']
        self.assertEqual((entry['count'], entry['counted']), (13, 'at least'))

    def test_a_place_is_the_work_package_wherever_it_lies(self):
        nested = self.root / 'work/2026/old-a'
        finding = lambda path: {'severity': 'critical', 'code': 'MISSING_ARTIFACT', 'message': str(path), 'next_action': 'Restore'}
        issues = [finding(nested / f'evidence/{i}') for i in range(9)] + [finding(self.root / f'work/2026/{i}') for i in range(8)] + [finding(f'/elsewhere/{i}') for i in range(7)]
        report = {'status': 'FAIL', 'critical': 24, 'warning': 0, 'codes': {'MISSING_ARTIFACT': 24}, 'info_codes': {}, 'checks': [], 'info': [], 'issues': issues}
        entries = self.c.brief(report, {str(nested)})['issues']
        self.assertEqual([(i['message'], i['count']) for i in entries], [(str(nested), 9), (str(self.root / 'work/2026'), 8), ('/elsewhere', 7)])
        # The place around the package is listed together with it, and says so.
        self.assertEqual([i.get('list_count') for i in entries], [None, 17, None])

    def test_the_command_a_folded_finding_names_lists_exactly_those(self):
        package = self.closed_package('job', extra=30)
        # Beside a registered object every file is named by itself; enough of them are folded, and this place needs quoting.
        place = self.root / "archive/it's 中文"; inner = place / 'inner'
        for i in range(20):
            self.put(place / f'{i}.txt'); self.put(inner / f'{i}.txt')
        for folder in (place, inner):
            self.c.register(str(folder / '0.txt'), 'historical-archive', 'archive')
        brief = self.c.doctor(brief=True)
        for code, where, number in (('UNREGISTERED_DURABLE_FILE', package, 30), ('UNREGISTERED_LIFECYCLE_FILE', place, 38)):
            entry, = self.found(brief, code)
            self.assertEqual((entry['message'], entry['count']), (str(where), number)); self.assertNotIn('list_count', entry)
            command = shlex.split(entry['list']); self.assertEqual(command[0], 'opencode-files')
            ran = self.cli(*command[1:]); self.assertEqual(ran.returncode, 2, ran.stderr)
            listed = json.loads(ran.stdout)
            self.assertEqual({i['code'] for i in listed['issues']}, {code}); self.assertEqual(len(listed['issues']), number)
            self.assertEqual(listed['listed'], {'codes': [code], 'under': str(where), 'findings': number, 'info': 0})
            self.assertEqual((listed['critical'], listed['codes']), (brief['critical'], brief['codes']))

    def test_folding_never_loses_a_finding(self):
        """Random reports: counts add up for every code, entries stay few, and each list command lists what its entry says."""
        rng = random.Random(99); packages = {str(self.root / 'work' / f'p{i}') for i in (1, 10, 11, 2, 3, 4)} | {str(self.root / 'work/2026/nested')}
        self.assertTrue(BRIEF_PLACES['critical'] <= 20 and BRIEF_PLACES['warning'] <= 6 and BRIEF_PATHS <= 6)
        roots = sorted(packages) + [str(self.root / 'work/unknown'), str(self.root / 'archive/managed/art_x'), str(self.root / 'archive'), '/elsewhere/a b', str(self.root), '/']
        for _ in range(300):
            issues = []
            for severity in ('critical', 'warning'):
                for code in rng.sample(['A', 'B', 'C'], rng.randrange(0, 4)):
                    for n in range(rng.choice([0, 1, 3, 4, 5, 12, 13, 60])):
                        message = os.path.join(rng.choice(roots), f'{rng.randrange(4)}/{n}') if rng.random() < 0.9 else 'no path'
                        issues.append({'severity': severity, 'code': code + severity, 'message': message, 'next_action': rng.choice(['one', 'two'])})
            report = {'status': 'FAIL', 'critical': 0, 'warning': 0, 'codes': {}, 'info_codes': {}, 'checks': [], 'info': [], 'issues': issues}
            brief = self.c.brief(report, packages)['issues']
            for code in {i['code'] for i in issues}:
                whole = [i for i in issues if i['code'] == code]; entries = [i for i in brief if i['code'] == code]; limit = BRIEF_PLACES[whole[0]['severity']]
                self.assertEqual(sum(i.get('count', 1) for i in entries), len(whole))
                self.assertEqual(entries == whole, len(whole) <= limit or len(entries) == len(whole))
                self.assertLessEqual(len(entries), limit)
                for entry in entries:
                    if 'count' not in entry:
                        self.assertIn(entry, whole); continue
                    self.assertLessEqual(len(entry['examples']), BRIEF_PATHS)
                    listed = whole
                    if '--under' in entry['list']:
                        under = shlex.split(entry['list'])[-1]; self.assertEqual(under, entry['message'])
                        listed = [i for i in whole if any(Path(p).is_relative_to(under) for p in finding_paths(i))]
                    self.assertEqual(entry.get('list_count', entry['count']), len(listed), entry)
                    if len({i['next_action'] for i in listed}) == 1:
                        self.assertEqual(entry['next_action'], listed[0]['next_action'])
                    if entry['count'] == len(listed) and len({i['next_action'] for i in listed}) > 1:
                        self.assertEqual(entry['next_action'], 'Each finding names its own next action; list them')

    def test_json_is_short_by_default_and_complete_on_request(self):
        self.closed_package('job', extra=50)
        self.put('archive/tidy/a/file'); self.put('archive/tidy/b/file')
        default = self.cli('doctor', '--json'); complete = self.cli('doctor', '--json', '--details')
        self.assertEqual((default.returncode, complete.returncode), (2, 2))
        short, whole = json.loads(default.stdout), json.loads(complete.stdout)
        self.assertEqual(short['list_all'], 'opencode-files doctor --json --details')
        self.assertEqual(whole['issues'], self.c.doctor()['issues']); self.assertEqual(whole['info'], self.c.doctor()['info'])
        self.assertEqual(len(whole['issues']), 51); self.assertEqual(len(short['issues']), 2)
        # The keys a reader of the old output knows are there in both.
        for key in ('status', 'critical', 'warning', 'issues', 'checks', 'info', 'artifacts', 'task_authority'):
            self.assertIn(key, short); self.assertIn(key, whole)
        for finding in short['issues'] + whole['issues']:
            self.assertTrue({'severity', 'code', 'message', 'next_action'} <= set(finding))
        # Asking for something else still fails: the totals are of everything.
        other = self.cli('doctor', '--json', '--code', 'MISSING_ARTIFACT'); listed = json.loads(other.stdout)
        self.assertEqual((other.returncode, listed['issues'], listed['status'], listed['critical']), (2, [], 'FAIL', 51))
        for args in (('--code', 'MISSING_ARTIFACT'), ('--under', str(self.package)), ('--details',), ()):
            self.assertEqual(self.cli('doctor', *args).returncode, 2, args)

    def test_under_is_a_path_not_a_prefix_and_takes_findings_without_a_path(self):
        self.put('archive/tidy/a'); self.put('archive/tidy-two/b'); (self.root / 'graph.json').write_text('{}'); self.c.registry.write_text('{')
        report = self.c.doctor(under=self.root / 'archive/tidy')
        self.assertEqual([i['message'] for i in report['issues']], [str(self.root / 'archive/tidy')])
        self.assertEqual(report['codes'], {'REGISTRY_INVALID': 1, 'GRAPH_STALE': 1, 'UNREGISTERED_LIFECYCLE_TREE': 2})
        self.assertEqual(self.c.doctor(under=self.root / 'archive')['listed']['findings'], 2)
        self.assertEqual([i['code'] for i in self.c.doctor(codes=['GRAPH_STALE', 'REGISTRY_INVALID'])['issues']], ['REGISTRY_INVALID', 'GRAPH_STALE'])

    def test_text_report_says_the_numbers(self):
        self.closed_package('job', extra=50); self.put('archive/tidy/a/file'); self.put('archive/tidy/b/file')
        for name in ('a', 'b', 'c'):
            (self.package / 'evidence' / name).write_text(name); self.c.register(str(self.package / 'evidence' / name))
        text = self.cli('doctor').stdout
        self.assertIn(f"UNREGISTERED_LIFECYCLE_TREE: {self.root / 'archive/tidy'} (2 files) — Preserve it", text)
        self.assertRegex(text, r'UNREGISTERED_DURABLE_FILE: \S+ \(50: logs/added \d+\.log, .*, …\) — .*: opencode-files doctor --json --code UNREGISTERED_DURABLE_FILE --under \S+job-')
        self.assertIn('UNREGISTERED_DURABLE_FILE 50  UNREGISTERED_LIFECYCLE_TREE 1', text)
        # Info is a total too: not the lines it is folded to, not what a narrowed list shows.
        self.assertIn('Critical: 51  Warning: 0  Info: 3', text); self.assertLess(len(text), 4000)
        self.assertIn('Critical: 51  Warning: 0  Info: 3', self.cli('doctor', '--code', 'MISSING_ARTIFACT').stdout)

    def test_numbers_beside_a_path(self):
        tree = {'files': 7, 'unreadable_folders': 0, 'counted': 'all'}
        self.assertEqual(doctor_numbers(tree), ' (7 files)')
        self.assertEqual(doctor_numbers({**tree, 'counted': 'at least', 'unreadable_folders': 2}), ' (at least 7 files; 2 folders could not be listed)')
        self.assertEqual(doctor_numbers({'count': 3, 'examples': ['a', 'b']}), ' (3: a, b, …)')
        self.assertEqual(doctor_numbers({'count': 2, 'examples': ['a', 'b']}), ' (2: a, b)'); self.assertEqual(doctor_numbers({}), '')

    def test_a_clean_workspace_passes_in_every_form(self):
        self.publish()
        for args in ((), ('--json',), ('--json', '--details'), ('--json', '--code', 'MISSING_ARTIFACT'), ('--details',), ('--under', str(self.package))):
            ran = self.cli('doctor', *args)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        brief = self.c.doctor(brief=True)
        self.assertEqual((brief['status'], brief['critical'], brief['warning'], brief['codes'], brief['issues']), ('PASS', 0, 0, {}, []))

    def test_long_lists_inside_one_finding_are_cut_in_the_short_report_only(self):
        for i in range(20):
            (self.package / 'evidence' / f'{i}.txt').write_text('evidence')
        handoff.publish(self.root, self.package, {'objective': 'fixture'})
        for i in range(20):
            (self.package / 'evidence' / f'{i}.txt').write_text('changed')
        full = self.found(self.c.doctor(), 'HANDOFF_STALE')[0]; brief = self.found(self.c.doctor(brief=True), 'HANDOFF_STALE')[0]
        self.assertEqual(len(full['issues']), 20)
        self.assertEqual((len(brief['issues']), brief['issues_total']), (BRIEF_PATHS, 20))

    def test_findings_without_a_path_fold_by_code(self):
        report = {'status': 'FAIL', 'critical': 30, 'warning': 0, 'codes': {'PENDING_OPERATION': 30}, 'info_codes': {}, 'checks': [], 'info': [],
                  'issues': [{'severity': 'critical', 'code': 'PENDING_OPERATION', 'message': 'waiting', 'next_action': 'Run reconcile', 'operation_id': f'op_{i}'} for i in range(30)]}
        entry, = self.c.brief(report, set())['issues']
        self.assertEqual((entry['count'], entry['examples'], entry['list']), (30, [f'op_{i}' for i in range(BRIEF_PATHS)], 'opencode-files doctor --json --code PENDING_OPERATION'))

    def test_paths_of_a_finding(self):
        self.assertEqual(finding_paths({'message': '/a/b'}), ['/a/b'])
        self.assertEqual(finding_paths({'message': "[Errno 13] Permission denied: '/a'", 'path': '/a/c'}), ['/a/c'])
        self.assertEqual(finding_paths({'message': 'waiting', 'paths': ['/a', '/b']}), ['/a', '/b'])
        self.assertEqual(finding_paths({'message': 'Registry differs'}), []); self.assertEqual(finding_paths({'code': 'X'}), [])


class OddInputTests(Fixture):
    """None of these ends the check: what cannot be examined is a finding, or nothing."""
    def test_names_and_any_stdout(self):
        for name in (b'bad-\xff.log', 'é😀.txt'.encode(), b'two\nlines'):
            with open(os.fsencode(self.package / 'logs') + b'/' + name, 'wb') as stream:
                stream.write(b'x')
        for encoding in ('utf-8', 'ascii', 'latin-1', 'gbk'):
            for args in (('--json',), ('--json', '--details'), ()):
                ran = self.cli('doctor', *args, env={'PYTHONIOENCODING': encoding}, text=False)
                self.assertEqual(ran.returncode, 0, (encoding, args, ran.stderr))
                if args:
                    report = json.loads(ran.stdout.decode(encoding))
                    self.assertEqual(report['codes'], {'PENDING_COLLECTION': 3})
                    self.assertEqual({Path(i['message']).name for i in report['issues']}, {os.fsdecode(b'bad-\xff.log'), 'é😀.txt', 'two\nlines'}, (encoding, args))
        self.assertEqual(self.cli('reconcile', env={'PYTHONIOENCODING': 'ascii'}).returncode, 0)
        self.assertEqual(json.loads(printable({'a': 'é\udcff'}, 'ascii')), {'a': 'é\udcff'}); self.assertEqual(printable('é\udcff', 'latin-1'), 'é\\udcff')
        # No stdout at all.
        shell = lambda *args: subprocess.run(['/bin/sh', '-c', 'exec "$@" >&-', 'sh', sys.executable, '-B', str(CLI), '--home', str(self.home), *args], stdin=subprocess.DEVNULL,
                                             env={**os.environ, 'OPENCODE_FILES_BOUND_HOME': str(self.home)}, stderr=subprocess.PIPE, text=True, timeout=60)
        self.assertEqual((shell('doctor', '--json').returncode, shell('doctor').returncode), (0, 0))
        self.put('archive/loose')
        self.assertEqual((shell('doctor', '--json').returncode, shell('doctor').returncode), (2, 2))

    def test_something_else_where_a_view_the_ledger_or_the_lock_should_be(self):
        for path, code in ((self.package / 'task.json', 'PACKAGE_VIEW_MISSING'), (self.root / 'graph.json', 'GRAPH_MISSING'), (self.c.registry, 'REGISTRY_INVALID'), (self.c.ledger, 'LEDGER_INVALID'), (self.c.store / 'lock', None)):
            kept = path.read_bytes(); path.unlink()
            for make in (os.mkfifo, os.mkdir):
                make(path)
                ran = self.cli('doctor', '--json')  # a child with a time limit: a pipe nobody writes to must not be waited for
                self.assertEqual(json.loads(ran.stdout)['codes'], {code: 1} if code else {}, (path.name, make))
                path.unlink() if make is os.mkfifo else path.rmdir()
            path.write_bytes(kept)
        self.assertEqual(self.c.doctor()['codes'], {})
        for other in ('/dev/null', self.root):
            with self.assertRaisesRegex(Conflict, 'Not a regular file'):
                regular_bytes(other)

    def test_views_that_are_json_but_no_view(self):
        self.publish(); registry = json.loads(self.c.registry.read_text())
        row = next(r for r in registry['artifacts'].values() if r['kind'] != 'work_package'); row['details']['physical'] = 'not an object'
        for path, text, code in ((self.c.registry, json.dumps(registry), 'REGISTRY_INVALID'), (self.c.registry, '[' * 100000, 'REGISTRY_INVALID'), (self.c.registry, '[]', 'REGISTRY_INVALID'),
                                 (self.root / 'graph.json', '[' * 100000, 'GRAPH_MISSING'), (self.root / 'graph.json', 'null', 'GRAPH_STALE'), (self.package / 'task.json', '[' * 100000, 'PACKAGE_VIEW_MISSING')):
            kept = path.read_bytes(); path.write_text(text)
            self.assertEqual(self.c.doctor()['codes'], {code: 1}, (path.name, text[:20])); path.write_bytes(kept)
        self.assertEqual(self.c.doctor()['codes'], {})

    def test_a_symlink_loop_above_a_reference_of_a_handoff(self):
        folder = self.package / 'evidence/sub'; folder.mkdir(); (folder / 'outside').write_text('x')
        self.c.register(str(folder / 'outside'), category='external'); handoff.publish(self.root, self.package, {'objective': 'fixture'})
        shutil.rmtree(folder); folder.symlink_to(folder)
        self.assertIn('HANDOFF_STALE', self.c.doctor()['codes'])

    @unittest.skipIf(os.geteuid() == 0, 'root can enter every folder')
    def test_folders_that_cannot_be_entered(self):
        self.publish(); closed = self.closed_package('closed', registered=1); (closed / 'plans/active').mkdir(parents=True)
        for folder, mode in ((self.package, 0), (self.package, 0o444), (closed / 'plans', 0), (closed / 'plans', 0o444), (self.package / 'logs', 0), (self.root / 'work', 0o444), (self.root / 'work', 0), (self.root / 'archive', 0)):
            folder.mkdir(exist_ok=True); kept = folder.stat().st_mode & 0o777; folder.chmod(mode)
            try:
                report = self.c.doctor(); ran = self.cli('doctor', '--json')
            finally:
                folder.chmod(kept)
            self.assertTrue(report['codes'], (folder, mode)); self.assertIn(ran.returncode, (0, 2), ran.stderr)
            if folder.name in ('plans', 'logs'):
                self.assertEqual(report['codes'], {'UNREADABLE_FOLDER': 1}, (folder, mode))
            self.assertEqual(json.loads(ran.stdout)['codes'], report['codes'])
        self.assertEqual(self.c.doctor()['codes'], {})

    def test_work_is_not_a_folder_and_a_package_folder_is_gone(self):
        (self.package / 'evidence/proof.txt').write_text('proof')
        handoff.publish(self.root, self.package, {'objective': 'fixture'})
        self.package.rename(self.home / 'moved-away')
        report = self.c.doctor()
        self.assertTrue({'HANDOFF_STALE', 'MISSING_ARTIFACT', 'PACKAGE_VIEW_MISSING'} <= set(report['codes']), report['codes'])
        self.assertEqual(self.cli('doctor', '--json').returncode, 2)
        (self.root / 'work').rmdir(); (self.root / 'work').write_text('not a folder')
        invalid, = [i for i in self.found(self.c.doctor(), 'PATH_INVALID') if i.get('path') == str(self.root / 'work')]
        self.assertEqual(invalid['severity'], 'critical')

    def test_folders_that_go_away_while_they_are_listed(self):
        for name in ('a', 'b', 'c'):
            (self.package / 'evidence' / name).mkdir(); (self.package / 'evidence' / name / 'file').write_text('x'); self.put(f'archive/tidy/{name}/file')
        self.put('archive/records/gone/file')
        walk = os.scandir; gone = []
        def vanishing(path='.'):
            here = path if isinstance(path, int) else os.fspath(path)
            if isinstance(here, str) and here.endswith(('/evidence/b', '/tidy/b', '/archive/records')) and here not in gone:
                gone.append(here); shutil.rmtree(here)
            return walk(path)
        with patch.object(os, 'scandir', vanishing):
            report = self.c.doctor()
        self.assertEqual(len(gone), 3)
        self.assertEqual({i['message'] for i in self.found(report, 'PENDING_COLLECTION')}, {str(self.package / 'evidence' / name / 'file') for name in ('a', 'c')})
        self.assertEqual([(t['files'], t['counted'], t['unreadable_folders']) for t in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')], [(2, 'all', 0)])
        self.assertNotIn('UNREADABLE_FOLDER', report['codes'])

    def test_a_broken_ledger_is_said_in_the_short_report_too(self):
        raw = self.c.ledger.read_bytes(); self.c.ledger.write_bytes(raw.replace(b'initialize', b'corruption', 1))
        ran = self.cli('doctor', '--json'); report = json.loads(ran.stdout)
        self.assertEqual((ran.returncode, report['status'], report['codes']), (2, 'FAIL', {'LEDGER_INVALID': 1}))
        self.assertEqual(self.cli('doctor').returncode, 2)

    def test_a_package_row_without_its_facts_is_refused_wherever_it_comes_from(self):
        folder = self.root / 'work/by-hand'; folder.mkdir(); before = self.c.ledger.read_bytes()
        row = self.c.row(str(folder), 'work_package')
        def bad(state, op):
            return {'paths': [str(folder)], 'changes': [{'before': None, 'after': row}], 'physical': [{'kind': 'none'}]}
        with self.assertRaisesRegex(Conflict, 'without its own facts'):
            self.c.run('register', {}, bad)
        self.assertEqual(self.c.ledger.read_bytes(), before)
        # What an earlier release left prepared is not committed by recovery either.
        with patch.object(Controller, 'invariants', lambda *_: None), patch.object(Controller, 'perform', side_effect=OSError('died')), self.assertRaises(OSError):
            self.c.run('register', {}, bad, 'op_from_before')
        self.assertEqual(self.c.reconcile(True)['status'], 'CONFLICT')
        self.assertEqual(self.c.doctor()['codes'], {'PENDING_OPERATION': 1, 'UNKNOWN_WORK_ENTRY': 1}); self.c.package_new('still-works')


class CostTests(Fixture):
    def test_the_ledger_is_replayed_once_however_many_handoffs_there_are(self):
        for i in range(3):
            package = Path(self.c.package_new(f'job-{i}')['directory']); (package / 'evidence/proof.txt').write_text('proof')
            handoff.publish(self.root, package, {'objective': 'fixture'})
        calls = []; read = Controller.read_events
        def counted(control_, *args, **kwargs):
            calls.append(1); return read(control_, *args, **kwargs)
        with patch.object(Controller, 'read_events', counted):
            report = self.c.doctor()
        self.assertEqual((report['critical'], len(calls)), (0, 1))
        (package / 'evidence/proof.txt').write_text('changed')
        self.assertIn('HANDOFF_STALE', self.c.doctor()['codes'])
        # The controller and the facts handed over are the ones that are read.
        mine = Controller(self.root); state = mine.read()
        with patch.object(mine, 'snapshot', side_effect=OSError('seen')):
            self.assertIn('seen', json.dumps(handoff.inspect(self.root, package, mine, state)['issues']))
        # A handoff inspected by itself starts from the sealed Registry.
        with patch.object(Controller, 'read_events', counted):
            self.assertEqual(handoff.inspect(self.root, package)['status'], 'NOT_PROVEN_STALE')
        self.assertEqual(len(calls), 1)

    def test_folding_many_findings_is_quick(self):
        issues = [{'severity': 'critical', 'code': 'X', 'message': str(self.root / f'archive/managed/{i % 50}/{i}'), 'next_action': 'look'} for i in range(100000)]
        started = time.monotonic(); looked = []; relative = Path.is_relative_to
        def counted(path, other):
            looked.append(1); return relative(path, other)
        with patch.object(control.Path, 'is_relative_to', counted):
            self.c.brief({'issues': issues, 'info': [], 'info_codes': {}}, {str(self.package)})
        self.assertLessEqual(len(looked), 200)  # for each folder, not for each finding
        self.assertLess(time.monotonic() - started, 5)

    def test_nothing_is_written_and_nothing_is_created(self):
        self.publish(); self.put('archive/tidy/a/file'); (self.package / 'logs/later.log').write_text('pending')
        before = self.files()
        self.c.doctor(); self.c.doctor(brief=True); self.c.reconcile()
        self.cli('doctor'); self.cli('doctor', '--json', '--details'); self.cli('reconcile')
        self.assertEqual(self.files(), before)
        empty = self.home / 'nothing/opencode'
        self.assertEqual(Controller(empty).doctor()['codes'], {'NOT_INITIALIZED': 1, 'REGISTRY_INVALID': 1, 'GRAPH_MISSING': 1})
        self.assertFalse(empty.exists())

    def test_no_archived_file_is_opened_and_nothing_is_opened_for_writing(self):
        row = self.publish(); self.c.mutate('archive', row['artifact_id'], row['revision']); kept = str(self.root / 'archive/managed' / row['artifact_id'] / 'a.txt')
        self.put('archive/tidy/a/file'); self.put('archive/loose'); self.put('quarantine/x/y'); (self.package / 'logs/later.log').write_text('pending'); (self.c.store / 'lock').unlink()
        code = ('import json, os, sys\nseen = []\n'
                'sys.addaudithook(lambda event, args: seen.append([event] + [a if isinstance(a, (str, int)) else None for a in args]) if event in ("open", "os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink", "os.link", "os.chmod", "os.truncate") else None)\n'
                'from control import Controller\nc = Controller(sys.argv[1]); del seen[:]\nc.doctor(); c.doctor(brief=True, count_seconds=None); c.reconcile()\nrows = list(seen); print(json.dumps(rows))')
        ran = subprocess.run([sys.executable, '-B', '-c', code, str(self.root)], cwd=CLI.parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        rows = json.loads(ran.stdout); opened = [r for r in rows if r[0] == 'open' and isinstance(r[1], str) and r[1].startswith(str(self.home))]
        self.assertTrue([r for r in opened if r[1] == kept]); self.assertFalse([r for r in rows if r[0] != 'open'])
        self.assertEqual({r[1] for r in opened if '/archive/' in r[1] or '/quarantine/' in r[1]}, {kept})
        self.assertFalse([r for r in opened if r[3] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)])
        self.assertFalse((self.c.store / 'lock').exists())


class ConcurrentTests(Fixture):
    def during(self, act, times=1):
        """Run `act` in another controller right after doctor has replayed the ledger, in its first `times` passes: the
        views and objects it then looks at are newer than the facts it compares them with."""
        fold = Controller.fold; left = [times]
        def meanwhile(control_, *args):
            state = fold(control_, *args)
            if control_ is self.c and left[0]:
                left[0] -= 1; act(left[0])
            return state
        return patch.object(Controller, 'fold', meanwhile)

    def passes(self):
        """Every pass doctor makes, with what it found."""
        examine = Controller.examine; seen = []
        def recorded(control_, *args):
            out = examine(control_, *args); seen.append(sorted({i['code'] for i in out[0]['issues']})); return out
        return seen, patch.object(Controller, 'examine', recorded)

    def commit(self, number):
        other = Controller(self.root); source = self.package / 'tmp' / f'other-{number}'; source.write_text('other session')
        other.register(str(self.package / 'evidence' / f'other-{number}'), source=str(source))

    def test_an_operation_that_commits_meanwhile_is_not_reported_as_drift(self):
        row = self.publish(); target = self.package / 'deliverables/moved.txt'; seen, recorded = self.passes()
        with recorded, self.during(lambda _: Controller(self.root).mutate('move', row['artifact_id'], row['revision'], str(target))):
            report = self.c.doctor()
        # The first pass did see it: the facts it replayed are older than everything it looked at.
        self.assertEqual([set(codes) for codes in seen], [{'REGISTRY_STALE', 'GRAPH_STALE', 'MISSING_ARTIFACT', 'PENDING_COLLECTION'}, set()])
        self.assertEqual((report['status'], report['critical'], report['warning'], report['codes']), ('PASS', 0, 0, {}))

    def test_when_it_never_settles_that_is_said_and_findings_stay(self):
        self.put('archive/loose'); seen, recorded = self.passes()
        with recorded, self.during(self.commit, times=9):
            report = self.c.doctor()
        self.assertEqual(len(seen), 2)
        changed, = self.found(report, 'CHANGED_DURING_CHECK')
        self.assertEqual((changed['severity'], report['codes']['CHANGED_DURING_CHECK'], report['status']), ('warning', 1, 'FAIL'))
        self.assertIn('UNREGISTERED_LIFECYCLE_FILE', report['codes'])
        self.assertEqual(report['critical'], len([i for i in report['issues'] if i['severity'] == 'critical']))
        self.assertEqual(report['warning'], len([i for i in report['issues'] if i['severity'] == 'warning']))
        seen.clear()
        with recorded:
            self.assertEqual(self.c.doctor()['codes'], {'UNREGISTERED_LIFECYCLE_FILE': 1})
        self.assertEqual(len(seen), 1)

    def test_the_second_pass_looks_at_the_archive_again(self):
        arriving, leaving = self.root / 'archive/arriving', self.root / 'archive/leaving'; arriving.mkdir(parents=True); self.put('archive/leaving/file')
        walk = Controller.unregistered_lifecycle
        def meanwhile(control_, *args):
            out = walk(control_, *args)
            if not (arriving / 'file').exists():
                (arriving / 'file').write_text('x'); (leaving / 'file').unlink(); self.commit(0)
            return out
        with patch.object(Controller, 'unregistered_lifecycle', meanwhile):
            report = self.c.doctor()
        self.assertEqual([(t['message'], t['files']) for t in self.found(report, 'UNREGISTERED_LIFECYCLE_TREE')], [(str(arriving), 1)])

    def holding(self, seconds):
        """Another process of the tool holds the lock for a while, or until told to give it back."""
        fd = os.open(self.c.store / 'lock', os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX); times = {}; told = threading.Event()
        def release():
            told.wait(seconds); times['released'] = time.monotonic(); os.close(fd)
        thread = threading.Thread(target=release); thread.start(); self.addCleanup(thread.join); self.addCleanup(told.set)
        return times, thread, told

    def test_it_waits_for_a_writer_and_holds_no_lock_while_checking(self):
        self.publish(); times, thread, _ = self.holding(1.6); checked = []; inside = []
        def watched(name):
            original = getattr(Controller, name)
            def free(control_, *args, **kwargs):
                checked.append(time.monotonic()); inside.append(name)
                other = os.open(self.c.store / 'lock', os.O_RDWR)
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another session may write at any moment
                finally:
                    os.close(other)
                return original(control_, *args, **kwargs)
            return patch.object(Controller, name, free)
        with watched('read_events'), watched('snapshot'), watched('graph'), watched('unregistered_lifecycle'):
            self.assertEqual(self.c.doctor()['status'], 'PASS')
        thread.join()
        self.assertEqual(set(inside), {'read_events', 'snapshot', 'graph', 'unregistered_lifecycle'})
        self.assertGreater(min(checked), times['released'])
        self.assertTrue(5 <= control.WRITER_SECONDS <= 20)

    def test_a_writer_that_is_still_running_is_said_and_not_waited_for_for_good(self):
        times, thread, told = self.holding(60); started = time.monotonic(); seen, recorded = self.passes()
        with patch.object(control, 'WRITER_SECONDS', 0.3), recorded:
            report = self.c.doctor()
        self.assertTrue(0.6 < time.monotonic() - started < 40); self.assertNotIn('released', times)
        self.assertEqual((len(seen), report['codes'], report['status']), (2, {'CHANGED_DURING_CHECK': 1}, 'PASS'))
        self.assertIs(self.c.wait_for_writer(0.2), False); told.set(); thread.join()
        self.assertIs(self.c.wait_for_writer(5), True)


class ReconcileTests(Fixture):
    def test_it_shows_the_short_report(self):
        self.closed_package('job', extra=50)
        report = json.loads(self.cli('reconcile').stdout)
        self.assertEqual((report['status'], report['doctor']['critical'], len(report['doctor']['issues'])), ('REPORT_ONLY', 50, 1))
        self.assertEqual(len(json.loads(self.cli('reconcile', '--details').stdout)['doctor']['issues']), 50)
        applied = json.loads(self.cli('reconcile', '--apply').stdout)
        self.assertEqual((applied['status'], len(applied['doctor']['issues'])), ('RECONCILED', 1))
        self.assertEqual(self.c.reconcile(True)['doctor']['critical'], 50)

    def test_a_workspace_that_cannot_be_checked_is_refused_before_anything_is_applied(self):
        row = self.publish(); target = self.package / 'deliverables/moved.txt'
        env = {'OPENCODE_CONTROL_FIXTURE': '1', 'OPENCODE_CONTROL_FAILPOINT': 'after_prepare'}
        self.assertEqual(self.cli('move', row['artifact_id'], str(target), '--expect', '1', env=env).returncode, 86)
        before = self.c.ledger.read_bytes()
        with patch.object(Controller, 'examine', side_effect=OSError('cannot be checked')), self.assertRaisesRegex(OSError, 'cannot be checked'):
            self.c.reconcile(True)
        self.assertEqual((self.c.ledger.read_bytes(), target.exists()), (before, False))
        # With a folder that cannot be entered it is checked, applied, and the receipt says what was done.
        if os.geteuid():
            shut = self.package / 'logs/sub'; shut.mkdir(); (shut / 'file').write_text('x'); shut.chmod(0o444)
            try:
                ran = self.cli('reconcile', '--apply')
            finally:
                shut.chmod(0o755)
            self.assertEqual((ran.returncode, json.loads(ran.stdout)['status'], target.exists()), (0, 'RECONCILED', True), ran.stderr)
            self.assertEqual(json.loads(ran.stdout)['doctor']['codes'], {'UNREADABLE_FOLDER': 1})


if __name__ == '__main__':
    unittest.main()
