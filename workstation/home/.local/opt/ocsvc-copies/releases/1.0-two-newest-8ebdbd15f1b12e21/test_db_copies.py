"""The rule on scratch files: a throwaway HOME with a small live database, an update history as the runner writes it, and go-live
folders made as the activators make them. Nothing outside the temporary folder is opened or changed."""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = Path(os.environ.get('DB_COPIES') or HERE / 'db_copies.py')
BASE = int(time.time()) - 1_000_000


def at(age):
    """The moment of age: 100 s apart each, so that the updates around them do not overlap."""
    return BASE + age * 100


def name_of(age, kind='update'):
    return f'{kind}-' + datetime.fromtimestamp(at(age) - 30).strftime('%Y%m%dT%H%M%S')


def load(home):
    old = os.environ.get('HOME')
    os.environ['HOME'] = str(home)
    try:
        spec = importlib.util.spec_from_file_location('db_copies_under_test', TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if old is None:
            del os.environ['HOME']
        else:
            os.environ['HOME'] = old
    return module


def database(path, count=40, messages=200, table='session_v2'):
    db = sqlite3.connect(path)
    db.execute(f'create table {table} (id text primary key, title text)')
    db.execute('create table session_message (id text primary key, data text)')
    db.executemany(f'insert into {table} values (?,?)', [(f'ses_{i}', 'x' * 200) for i in range(count)])
    db.executemany('insert into session_message values (?,?)', [(f'msg_{i}', 'y' * 900) for i in range(messages)])
    db.commit()
    db.close()


class Rule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='db-copies-')
        self.home = Path(self.tmp.name).resolve()
        self.m = load(self.home)
        self.m.POLL, self.m.SETTLE, self.m.LINK = 0.02, 0, TOOL
        self.m.LIVE.parent.mkdir(parents=True)
        database(self.m.LIVE, 41, 210)
        self.m.STATE.mkdir(parents=True)

    def tearDown(self):
        for root, folders, _ in os.walk(self.home):
            for name in folders:
                path = os.path.join(root, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o700)
        self.tmp.cleanup()

    # ---- the scene
    def update(self, age, status='PASS', kind='update', words='user:go live'):
        """An update that ran around that moment, as the runner notes it when it ends."""
        with self.m.HISTORY.open('a') as stream:
            stream.write(json.dumps({'at': datetime.fromtimestamp(at(age) + 30).astimezone().isoformat(timespec='seconds'), 'id': name_of(age, kind), 'status': status, 'authorization': words}, ensure_ascii=False) + '\n')
        return name_of(age, kind)

    def copy(self, age, package='2026-11-20-work', name=None, count=40, messages=200, status='PASS', made=None, table='session_v2'):
        """A go-live folder of that moment: preimages, then a copy; and the update that made it (status None: no update did)."""
        folder = self.m.WORK / package / 'backups' / (name or f'activation-{age}')
        folder.mkdir(parents=True)
        for sign in ('manifest.json', 'report.md', 'opencode.jsonc', 'restart.log'):
            (folder / sign).write_text(f'{sign} of {folder.name}')
        path = folder / 'opencode.db'
        database(path, count, messages, table)
        path.chmod(0o600)
        self.touch(path, at(age) if made is None else made)
        if status:
            self.update(age, status)
        return path

    def touch(self, path, moment):
        os.utime(path, (moment, moment))

    def cut(self, path, age, size=8192):
        with path.open('r+b') as stream:
            stream.truncate(size)
        self.touch(path, at(age))

    def after(self, age, **more):
        return self.m.after(name_of(age), at(age) - 30, **more)

    def there(self, *paths):
        return [p.exists() for p in paths]

    def receipts(self, phase='done'):
        return [x for x in map(json.loads, self.m.RECEIPTS.read_text().splitlines()) if x['phase'] == phase] if self.m.RECEIPTS.exists() else []

    def tree(self):
        out = {}
        for root, folders, files in os.walk(self.home):
            for name in folders + files:
                path = os.path.join(root, name)
                st = os.lstat(path)
                out[path] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino, st.st_nlink)
        return out

    def brief(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.m.show(brief=True)
        return out.getvalue().strip()

    def listing(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.m.show()
        return out.getvalue().splitlines()

    # ---- what goes and what stays
    def test_the_two_newest_go_lives_stay_and_the_folders_keep_everything_else(self):
        a, b, c, d = [self.copy(age, package=p) for age, p in ((10, '2026-11-20-a'), (20, '2026-11-21-b'), (30, '2026-11-21-b'), (40, '2026-11-22-c'))]
        before = {str(f): (f.read_bytes(), f.stat().st_mode, f.stat().st_mtime_ns) for p in (a, b, c, d) for f in p.parent.iterdir() if f.name != 'opencode.db'}
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [False, False, True, True])
        self.assertEqual([x['path'] for x in entry['removed']], [str(a), str(b)])
        self.assertEqual(entry['golives'], [str(d), str(c)])
        for f, (data, mode, mtime) in before.items():
            st = os.stat(f)
            self.assertEqual((Path(f).read_bytes(), st.st_mode, st.st_mtime_ns), (data, mode, mtime))
        note = json.loads((a.parent / 'opencode.db.removed.json').read_text())
        self.assertEqual((note['update'], note['stay'], note['sessions']), (name_of(40), [str(d), str(c)], 40))
        self.assertEqual(stat.S_IMODE(os.stat(a.parent / 'opencode.db.removed.json').st_mode), 0o600)

    def test_it_is_the_time_of_the_copy_that_counts_not_the_name_of_its_folder(self):
        old, mid, new = self.copy(10, name='activation-999'), self.copy(20, name='activation-5'), self.copy(30, name='activation-1')
        self.after(30)
        self.assertEqual(self.there(old, mid, new), [False, True, True])

    def test_a_third_go_live_is_the_only_one_to_go_from_then_on(self):
        a, b = self.copy(10), self.copy(20)
        self.assertEqual(self.after(20)['removed'], [])
        c = self.copy(30)
        self.assertEqual(len(self.after(30)['removed']), 1)
        self.assertEqual(self.there(a, b, c), [False, True, True])

    def test_places_belong_to_go_lives_that_passed(self):
        """Two attempts that failed, then one that passed: the copy from before the first attempt, and the one of the go-live before, stay."""
        before, good = self.copy(10), self.copy(20)
        one, two, three = self.copy(30, status='FAILED'), self.copy(40, status='FAILED'), self.copy(50)
        entry = self.after(50)
        self.assertEqual(self.there(before, good, one, two, three), [False, True, True, True, True])
        self.assertEqual(entry['golives'], [str(three), str(good)])
        four = self.copy(60)
        self.after(60)
        self.assertEqual(self.there(good, one, two, three, four), [False, False, False, True, True])

    def test_two_copies_of_one_update_are_one_go_live_and_its_first_is_the_one_that_counts(self):
        a, b = self.copy(10), self.copy(20)
        first, second = self.copy(30, name='activation-first', made=at(30) - 10), self.copy(30, name='activation-second', made=at(30) + 10, status=None)
        entry = self.after(30)
        self.assertEqual(entry['golives'], [str(first), str(b)])
        self.assertEqual(self.there(a, b, first, second), [False, True, True, True])

    def test_a_copy_no_update_made_takes_no_place(self):
        a, b, c = self.copy(10), self.copy(20, status=None), self.copy(30)
        entry = self.after(30)
        self.assertEqual(self.there(a, b, c), [True] * 3)
        self.assertEqual(entry['golives'], [str(c), str(a)])

    def test_an_old_copy_that_was_touched_later_takes_no_place(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        self.touch(a, at(25))
        entry = self.after(30)
        self.assertEqual((entry['golives'], self.there(a, b, c)), ([str(c), str(b)], [True] * 3))

    def test_one_made_with_a_keep_file_stays_whatever_its_age(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        (a.parent / 'opencode.db.keep').write_text('the user has not decided\n')
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [True, False, True, True])
        self.assertEqual(entry['kept'], [{'path': str(a), 'why': 'the user has not decided'}])

    def test_a_keep_file_put_there_at_the_last_moment_counts(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        self.swap(lambda: (a.parent / 'opencode.db.keep').write_text(''))
        entry = self.after(30)
        self.assertTrue(a.exists())
        self.assertEqual(entry['left'], [{'path': str(a), 'why': 'kept by its .keep file'}])

    # ---- when nothing goes
    def nothing(self, age, *paths, say=None):
        entry = self.after(age)
        self.assertEqual((entry['removed'], self.there(*paths)), ([], [True] * len(paths)))
        self.assertIn(say or 'nothing removed', entry['outcome'])
        return entry

    def test_nothing_goes_when_the_update_made_no_copy(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.update(40)
        self.nothing(40, *made, say='made no copy')

    def test_nothing_goes_without_copies(self):
        self.update(10)
        self.assertIn('made no copy', self.after(10)['outcome'])

    def test_a_copy_of_a_later_update_is_not_this_ones(self):
        """An update that made no copy, whose step runs late: the copy that is there by then is another's."""
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.update(40)
        made.append(self.copy(50, status='FAILED'))
        self.nothing(40, *made, say='made no copy')

    def test_a_copy_dated_in_the_future_is_nobodys(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        future = self.copy(60, status=None, made=time.time() + 90_000)
        self.update(40)
        entry = self.nothing(40, *made, future, say='made no copy')
        self.assertIn('future', entry['apart'][0]['why'])

    def test_a_step_runs_once_for_its_update(self):
        a, b = self.copy(10), self.copy(20)
        self.after(20)
        c = self.copy(30)
        self.after(30)
        self.assertEqual(self.there(a, b, c), [False, True, True])
        (c.parent / 'opencode.db.keep').write_text('')
        d = self.copy(40, status='FAILED')
        self.assertIn('already done', self.after(30)['outcome'])
        self.assertIn('already done', self.after(20)['outcome'])
        self.assertEqual(self.there(b, c, d), [True] * 3)

    def test_nothing_goes_when_the_update_did_not_pass(self):
        made = [self.copy(10), self.copy(20)]
        for age, status in ((30, 'FAILED'), (40, 'FAILED_BUSY_TIMEOUT'), (50, 'READY_BARRIER_MISSING')):
            made.append(self.copy(age, status=status))
            self.nothing(age, *made, say=status)

    def test_nothing_goes_when_the_update_never_ends(self):
        made = [self.copy(10), self.copy(20), self.copy(30, status=None)]
        entry = self.after(30, wait=0.1)
        self.assertIn('did not end', entry['outcome'])
        self.assertEqual(self.there(*made), [True] * 3)

    def test_it_waits_for_the_update_and_reads_its_own_line(self):
        made = [self.copy(10), self.copy(20), self.copy(30, status=None)]
        threading.Timer(0.15, lambda: self.update(30, 'FAILED')).start()
        entry = self.after(30, wait=5)
        self.assertIn('FAILED', entry['outcome'])
        self.assertEqual(self.there(*made), [True] * 3)

    def test_a_line_of_the_same_name_from_before_it_began_is_another_ones(self):
        made = [self.copy(10), self.copy(20), self.copy(30, status=None)]
        with self.m.HISTORY.open('a') as stream:
            stream.write(json.dumps({'at': datetime.fromtimestamp(at(30) - 3600).astimezone().isoformat(), 'id': name_of(30), 'status': 'PASS'}) + '\n')
        self.assertIn('did not end', self.after(30, wait=0.1)['outcome'])
        self.assertEqual(self.there(*made), [True] * 3)

    def test_a_history_with_other_separators_and_other_lines_is_read(self):
        a, b = self.copy(10), self.copy(20)
        with self.m.HISTORY.open('a') as stream:
            stream.write('[1, 2]\n"words"\n7\nnot json\n')
        c = self.copy(30, status=None)
        self.update(30, words='user:go live now\u0085please')
        self.assertEqual(len(self.after(30)['removed']), 1)
        self.assertEqual(self.there(a, b, c), [False, True, True])

    def test_a_rollback_removes_nothing(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.update(40, kind='rollback')
        with self.assertRaises(SystemExit):
            self.m.after(name_of(40, 'rollback'), at(40) - 30)
        self.assertEqual(self.there(*made), [True] * 3)

    def test_nothing_goes_when_the_new_copy_is_cut_short(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.cut(made[2], 30, made[2].stat().st_size - 4096)
        self.nothing(30, *made, say='not whole')

    def test_nothing_goes_when_the_new_copy_is_damaged_inside(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        with made[2].open('r+b') as stream:
            stream.seek(4096 * 3)
            stream.write(os.urandom(4096 * 4))
        self.touch(made[2], at(30))
        self.nothing(30, *made, say='not sound')

    def test_damage_where_the_counts_do_not_look_is_seen(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        db = sqlite3.connect(made[2])
        db.execute('create table other (x text)')
        db.executemany('insert into other values (?)', [('z' * 900,) for _ in range(100)])
        db.commit()
        db.close()
        with made[2].open('r+b') as stream:
            stream.seek(-4096 * 3, os.SEEK_END)
            stream.write(os.urandom(4096 * 2))
        self.touch(made[2], at(30))
        self.assertEqual(self.m.counts(made[2]), (40, 200))
        self.nothing(30, *made, say='quick_check')

    def test_nothing_goes_when_the_new_copy_is_of_something_else(self):
        made = [self.copy(10), self.copy(20)]
        for age, kinds, say in ((30, {'count': 0}, 'sessions'), (40, {'count': 5}, 'sessions'), (50, {'messages': 20}, 'messages'), (60, {'table': 'session_v3'}, 'no sessions')):
            made.append(self.copy(age, **kinds))
            self.nothing(age, *made, say=say)

    def test_nothing_goes_when_only_one_go_live_is_sound(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.cut(made[0], 10), self.cut(made[1], 20)
        self.nothing(30, *made, say='1 go-live that passed')

    def test_with_one_go_live_nothing_is_listed_as_going(self):
        self.copy(10, status='FAILED'), self.copy(20, status=None), self.copy(30)
        self.assertEqual([line.split()[0] for line in self.listing()], ['go-live', 'since', 'since'])

    def test_an_unsound_older_copy_is_left_and_takes_no_place(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        self.cut(c, 30)
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [False, True, True, True])
        self.assertEqual([x['path'] for x in entry['unsound']], [str(c)])

    def test_an_unsound_first_copy_of_the_older_go_live_is_left(self):
        a = self.copy(10)
        bad, good = self.copy(20, name='activation-first', made=at(20) - 10), self.copy(20, name='activation-second', made=at(20) + 10, status=None)
        c = self.copy(30)
        with bad.open('r+b') as stream:
            stream.truncate(8192)
        self.touch(bad, at(20) - 10)
        entry = self.after(30)
        self.assertEqual((entry['golives'], self.there(a, bad, good, c)), ([str(c), str(good)], [False, True, True, True]))
        self.assertEqual(([x['path'] for x in entry['unsound']], entry['left']), ([str(bad)], []))

    def test_nothing_goes_when_the_live_database_cannot_be_read(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.m.LIVE.rename(self.home / 'moved.db')
        self.nothing(30, *made, say='live database cannot be read')

    def test_what_the_live_database_has_lost_is_left_for_a_person(self):
        """All messages gone two go-lives ago: the copies since are faithful, and the last one that has them must not go."""
        a = self.copy(10, messages=200)
        self.m.LIVE.unlink()
        database(self.m.LIVE, 41, 0)
        b, c = self.copy(20, messages=0), self.copy(30, messages=0)
        entry = self.after(30)
        self.assertEqual(self.there(a, b, c), [True] * 3)
        self.assertIn('a person should look', entry['left'][0]['why'])

    def test_sessions_the_live_database_has_lost_are_left_for_a_person(self):
        a, b, c = self.copy(10, count=90), self.copy(20, count=44), self.copy(30, count=42)
        self.assertIn('a person should look', self.after(30)['left'][0]['why'])
        self.assertEqual(self.there(a, b, c), [True] * 3)

    def test_deletions_of_a_usual_size_do_not_hold_anything_back(self):
        a, b, c = self.copy(10, count=80, messages=380), self.copy(20, count=60, messages=300), self.copy(30, count=41, messages=200)
        self.assertEqual(len(self.after(30)['removed']), 1)
        self.assertEqual(self.there(a, b, c), [False, True, True])

    def test_more_than_the_limit_at_once_is_for_a_person(self):
        made = [self.copy(age) for age in range(10, 90, 10)]
        entry = self.after(80)
        self.assertEqual(self.there(*made), [True] * 8)
        self.assertIn('more than 4', entry['outcome'])
        entry = self.m.apply('by hand, user:yes')
        self.assertEqual(self.there(*made), [False] * 6 + [True] * 2)
        self.assertEqual(len(entry['removed']), 6)

    def test_exactly_the_limit_goes(self):
        made = [self.copy(age) for age in range(10, 70, 10)]
        self.after(60)
        self.assertEqual(self.there(*made), [False] * 4 + [True] * 2)

    def test_nothing_goes_once_the_tool_is_no_longer_the_installed_one(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.m.LINK = self.home / 'nothing.py'
        self.nothing(30, *made, say='no longer the installed')

    # ---- what is never a candidate
    def apart(self, path, why):
        for age in (1000, 2000, 3000):
            self.copy(age, package='2026-11-30-later')
        entry = self.after(3000)
        self.assertTrue(os.path.lexists(path), why)
        self.assertTrue(any(x['path'] == str(path) and why in x['why'] for x in entry['apart']), entry['apart'])
        self.assertEqual(len(entry['removed']), 1)
        return entry

    def test_a_symbolic_link_is_never_followed(self):
        real = self.home / 'elsewhere.db'
        database(real)
        folder = self.m.WORK / '2026-11-10-link/backups/activation-1'
        folder.mkdir(parents=True)
        (folder / 'manifest.json').write_text('')
        (folder / 'opencode.db').symlink_to(real)
        self.apart(folder / 'opencode.db', 'symbolic link')
        self.assertTrue(real.exists())

    def test_a_linked_folder_or_package_is_never_entered(self):
        real = self.home / 'real'
        (real / 'backups/activation-1').mkdir(parents=True)
        (real / 'backups/activation-1/manifest.json').write_text('')
        database(real / 'backups/activation-1/opencode.db')
        self.touch(real / 'backups/activation-1/opencode.db', BASE)
        self.m.WORK.mkdir(parents=True)
        (self.m.WORK / '2026-11-10-package').symlink_to(real)
        (self.m.WORK / '2026-11-11-backups').mkdir()
        (self.m.WORK / '2026-11-11-backups/backups').symlink_to(real / 'backups')
        (self.m.WORK / '2026-11-12-folder/backups').mkdir(parents=True)
        (self.m.WORK / '2026-11-12-folder/backups/activation-1').symlink_to(real / 'backups/activation-1')
        entry = self.apart(self.m.WORK / '2026-11-12-folder/backups/activation-1/opencode.db', 'symbolic link')
        self.assertTrue((real / 'backups/activation-1/opencode.db').exists())
        self.assertEqual(len(entry['apart']), 1, 'a linked package or a linked backups folder is not looked into at all')

    def test_a_file_with_a_second_name_is_never_removed(self):
        path = self.copy(5)
        os.link(path, self.home / 'second name.db')
        self.apart(path, 'hard links')

    def test_a_file_at_two_paths_is_never_removed_and_takes_no_place(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        same = self.m.identity
        ino, other = os.lstat(b).st_ino, os.lstat(c).st_ino
        self.m.identity = lambda st: [st.st_dev, ino if st.st_ino == other else st.st_ino, st.st_size, st.st_mtime_ns]
        entry = self.after(30)
        self.m.identity = same
        self.assertEqual(self.there(a, b, c), [True] * 3)
        self.assertEqual([x['why'] for x in entry['apart']], ['the same file at more than one path'] * 2)

    def test_the_live_database_is_never_removed_whatever_it_is_called(self):
        folder = self.m.WORK / '2026-11-10-live/backups/activation-1'
        folder.mkdir(parents=True)
        (folder / 'manifest.json').write_text('')
        os.link(self.m.LIVE, folder / 'opencode.db')
        self.touch(self.m.LIVE, BASE)
        self.apart(folder / 'opencode.db', 'live database')
        self.assertTrue(self.m.LIVE.exists())

    def test_one_with_a_log_of_its_own_is_left(self):
        path = self.copy(5)
        Path(f'{path}-wal').write_bytes(b'x' * 100)
        self.apart(path, 'its own wal')

    def test_one_with_a_journal_of_its_own_is_left(self):
        path = self.copy(5)
        Path(f'{path}-journal').write_bytes(b'x' * 100)
        self.apart(path, 'its own journal')

    def test_one_that_is_not_beside_what_an_activation_keeps_is_left(self):
        folder = self.m.WORK / '2026-11-10-other/backups/activation-1'
        folder.mkdir(parents=True)
        database(folder / 'opencode.db')
        self.touch(folder / 'opencode.db', BASE)
        self.apart(folder / 'opencode.db', 'not beside')

    def test_one_that_is_no_database_is_left(self):
        path = self.copy(5)
        path.write_text('hello')
        self.touch(path, at(5))
        self.apart(path, 'not a SQLite file')

    def test_a_folder_of_that_name_is_left(self):
        path = self.copy(5)
        path.unlink()
        path.mkdir()
        self.apart(path, 'not a plain file')

    def test_one_that_belongs_to_another_user_is_left(self):
        path = self.copy(5)
        uid = os.getuid()
        self.m.os = type('os', (), {**{k: getattr(os, k) for k in dir(os)}, 'getuid': staticmethod(lambda: uid + 1)})
        try:
            self.assertEqual(self.m.why_not(path, None), 'belongs to another user')
        finally:
            self.m.os = os

    def test_another_kind_of_database_is_left(self):
        for number, kinds in enumerate(({'table': 'something'}, {'table': 'session'}, {'count': 0})):
            self.copy(1 + number, package=f'2026-11-0{number}-other', **kinds)
        for age in (1000, 2000, 3000):
            self.copy(age, package='2026-11-30-later')
        entry = self.after(3000)
        self.assertEqual(sorted(x['why'] for x in entry['left']), ['it holds no sessions'] * 3)
        self.assertEqual(len(entry['removed']), 1)

    def test_other_shapes_are_reported_and_never_removed(self):
        self.m.OTHER_MIN = 1000
        others = []
        for where in ('2026-11-10-p/backups/activation-1/opencode.db.private', '2026-11-10-p/backups/files-copy-1/opencode.db', '2026-11-10-p/tmp/native-preimage-1/opencode.db',
                      '2026-11-10-p/backups/opencode.db.pre-reclaim.bak', '2026-11-10-p/evidence/opencode.db'):
            path = self.m.WORK / where
            path.parent.mkdir(parents=True, exist_ok=True)
            (path.parent / 'manifest.json').write_text('')
            database(path)
            self.touch(path, BASE)
            others.append(path)
        archive = self.home / 'opencode/archive/x/backups/activation-1/opencode.db'
        archive.parent.mkdir(parents=True)
        (archive.parent / 'manifest.json').write_text('')
        database(archive)
        deeper = self.m.WORK / '2026-11-10-p/backups/deeper/activation-1/opencode.db'
        deeper.parent.mkdir(parents=True)
        (deeper.parent / 'manifest.json').write_text('')
        database(deeper)
        for age in (1000, 2000, 3000):
            self.copy(age)
        entry = self.after(3000)
        self.assertEqual(len(entry['removed']), 1)
        self.assertEqual(self.there(*others, archive, deeper), [True] * 7)
        self.assertEqual(sorted(x['path'] for x in entry['others']), sorted(map(str, [*others, deeper])))

    # ---- what stops one thing and not the rest
    def test_a_package_that_cannot_be_looked_into_does_not_stop_the_rest(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        closed = [self.m.WORK / '2026-11-01-closed', self.m.WORK / '2026-11-02-backups', self.m.WORK / '2026-11-03-folder']
        (closed[0]).mkdir()
        (closed[1] / 'backups').mkdir(parents=True)
        (closed[2] / 'backups/activation-1').mkdir(parents=True)
        for path in (closed[0], closed[1] / 'backups', closed[2] / 'backups/activation-1'):
            os.chmod(path, 0)
        self.assertIn('3 set aside', self.brief())
        entry = self.after(30)
        self.assertEqual(self.there(a, b, c), [False, True, True])
        self.assertEqual(len(entry['apart']), 3)

    def test_a_plain_file_of_such_a_name_is_nothing(self):
        """Activators leave files beside their folders: activation-588.json.before-headline-fix (2026-11-23)."""
        self.copy(10), self.copy(20), self.copy(30)
        (self.m.WORK / '2026-11-20-work/backups/activation-588.json.before-headline-fix').write_text('{}')
        os.chmod(self.m.WORK / '2026-11-20-work/backups/activation-588.json.before-headline-fix', 0o600)
        self.assertNotIn('set aside', self.brief())
        self.assertEqual(self.after(30)['apart'], [])

    def test_one_that_cannot_be_removed_does_not_stop_the_rest(self):
        a, b, c, d = self.copy(10, package='2026-11-01-ro'), self.copy(20), self.copy(30), self.copy(40)
        os.chmod(a.parent, 0o500)
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [True, False, True, True])
        self.assertEqual([x['path'] for x in entry['left']], [str(a)])

    def test_what_has_gone_is_on_record_when_the_rest_fails(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        self.m.others = lambda known: 1 / 0
        entry = self.after(30)
        self.assertIn('stopped by ZeroDivisionError', entry['outcome'])
        self.assertEqual([x['path'] for x in self.receipts('removed')], [str(a)])
        self.assertEqual(self.receipts('decided')[0]['going'], [str(a)])
        self.assertEqual(len(self.receipts()), 1)

    def test_every_removal_is_on_record_before_the_next(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        remove = self.m.remove

        def once(copy, stay, update):
            if copy['path'] == str(b):
                raise KeyboardInterrupt
            return remove(copy, stay, update)
        self.m.remove = once
        with self.assertRaises(KeyboardInterrupt):
            self.after(40)
        self.assertEqual(self.there(a, b, c, d), [False, True, True, True])
        self.assertEqual([x['path'] for x in self.receipts('removed')], [str(a)])

    def test_a_name_that_is_no_text_is_no_trouble(self):
        self.m.OTHER_MIN = 1000
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        odd = os.fsencode(self.m.WORK / '2026-11-20-work') + b'/tmp/\xff\xfe.db'
        os.makedirs(os.path.dirname(odd))
        database(os.fsdecode(odd))
        entry = self.after(30)
        self.assertEqual(self.there(a, b, c), [False, True, True])
        self.assertEqual(len(entry['others']), 1)
        self.assertEqual(len(self.receipts()), 1)
        command = ('import sys; sys.dont_write_bytecode = True; import importlib.util as u; s = u.spec_from_file_location("m", sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m); m.OTHER_MIN = 1000; m.show()')
        run = subprocess.run([sys.executable, '-c', command, str(TOOL)], env={**os.environ, 'HOME': str(self.home), 'PYTHONIOENCODING': 'utf-8'}, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(b'other', run.stdout)

    # ---- between looking and removing
    def swap(self, act):
        decide = self.m.decide
        self.m.decide = lambda copies, live=None: (decide(copies, live), act())[0]

    def test_one_that_changed_in_between_is_left(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        self.swap(lambda: self.touch(a, at(11)))
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [True, False, True, True])
        self.assertEqual(entry['left'], [{'path': str(a), 'why': 'it changed since it was looked at'}])

    def test_one_that_got_a_second_name_in_between_is_left(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        self.swap(lambda: os.link(a, self.home / 'someone needs it.db'))
        entry = self.after(30)
        self.assertTrue(a.exists())
        self.assertIn('hard links', entry['left'][0]['why'])

    def test_one_whose_package_became_a_link_in_between_is_left(self):
        a, b, c = self.copy(10, package='2026-11-01-moved'), self.copy(20), self.copy(30)
        package = self.m.WORK / '2026-11-01-moved'

        def act():
            package.rename(self.home / 'elsewhere')
            package.symlink_to(self.home / 'elsewhere')
        self.swap(act)
        entry = self.after(30)
        self.assertTrue(a.exists())
        self.assertIn('symbolic link', entry['left'][0]['why'])

    def test_one_that_was_replaced_by_a_link_in_between_is_left(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        target = self.home / 'mine.db'
        database(target)

        def act():
            a.unlink()
            a.symlink_to(target)
        self.swap(act)
        self.after(30)
        self.assertTrue(a.is_symlink() and target.exists())

    def test_nothing_more_goes_once_one_of_the_two_is_gone(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        self.swap(d.unlink)
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c), [True] * 3)
        self.assertEqual(len(entry['left']), 2)

    def test_nothing_more_goes_once_one_of_the_two_has_changed(self):
        a, b, c, d = self.copy(10), self.copy(20), self.copy(30), self.copy(40)
        self.swap(lambda: self.touch(c, at(31)))
        entry = self.after(40)
        self.assertEqual(self.there(a, b, c, d), [True] * 4)
        self.assertEqual(len(entry['left']), 2)

    def test_one_that_is_open_is_left(self):
        a, b, c = self.copy(10), self.copy(20), self.copy(30)
        child = subprocess.Popen([sys.executable, '-c', 'import sys; f = open(sys.argv[1], "rb"); print("open", flush=True); sys.stdin.read()', str(a)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            child.stdout.readline()
            entry = self.after(30)
            self.assertTrue(a.exists())
            self.assertIn(f'open in process {child.pid}', entry['left'][0]['why'])
        finally:
            child.communicate(b'')

    def test_two_runs_at_once_remove_what_one_would(self):
        made = [self.copy(age) for age in (10, 20, 30, 40)]
        script = ('import sys, json; sys.dont_write_bytecode = True; import importlib.util as u; s = u.spec_from_file_location("m", sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m); '
                  'm.SETTLE = 0; m.LINK = sys.argv[1]; print(json.dumps(m.after(sys.argv[2], float(sys.argv[3]))))')
        runs = [subprocess.Popen([sys.executable, '-c', script, str(TOOL), name_of(40), str(at(40) - 30)], env={**os.environ, 'HOME': str(self.home)}, stdout=subprocess.PIPE) for _ in range(3)]
        out = [json.loads(r.communicate(timeout=60)[0]) for r in runs]
        self.assertEqual(self.there(*made), [False, False, True, True])
        self.assertEqual(sorted(len(o['removed']) for o in out), [0, 0, 2])
        self.assertTrue(all(not o['left'] for o in out), out)
        self.assertEqual((len(self.receipts()), len(self.receipts('removed'))), (1, 2))

    # ---- the check of a copy
    def test_a_check_is_done_once_for_as_long_as_the_file_is_the_same(self):
        a, b = self.copy(10), self.copy(20)
        looked = []
        whole = self.m.whole
        self.m.whole = lambda path: (looked.append(path), whole(path))[1]
        self.after(20)
        self.assertEqual(sorted(looked), [str(a), str(b)])
        c = self.copy(30)
        self.after(30)
        self.assertEqual(looked[2:], [str(c)])
        self.touch(c, at(30) + 1)
        self.copy(40)
        self.after(40)
        self.assertEqual(len(looked), 5)

    def test_a_note_of_another_file_is_not_believed(self):
        made = [self.copy(10), self.copy(20), self.copy(30)]
        self.cut(made[2], 30)
        (made[2].parent / 'opencode.db.checked.json').write_text(json.dumps({'identity': [1, 2, 3, 4], 'quick_check': 'ok', 'sessions': 40, 'messages': 200}))
        self.nothing(30, *made, say='not whole')

    def test_a_note_that_says_it_was_not_ok_is_looked_at_again(self):
        a, b = self.copy(10), self.copy(20)
        (b.parent / 'opencode.db.checked.json').write_text(json.dumps({'identity': self.m.identity(os.lstat(b)), 'quick_check': 'row 1 missing', 'sessions': 40, 'messages': 200}))
        self.after(20)
        self.assertEqual(json.loads((b.parent / 'opencode.db.checked.json').read_text())['quick_check'], 'ok')

    def test_a_note_is_never_written_through_another_name(self):
        a, b = self.copy(10), self.copy(20)
        mine = self.home / 'mine.txt'
        mine.write_text('mine')
        os.link(mine, b.parent / 'opencode.db.checked.json')
        self.after(20)
        self.assertEqual(mine.read_text(), 'mine')

    def test_a_copy_is_read_without_touching_its_folder(self):
        """immutable: no -shm and no -wal appear beside a copy whose header says WAL."""
        a, b = self.copy(10), self.copy(20)
        for path, age in ((a, 10), (b, 20)):
            db = sqlite3.connect(path)
            db.execute('pragma journal_mode=wal')
            db.execute("insert into session_message values ('late','z')")
            db.commit()
            db.close()
            self.touch(path, at(age))
        self.after(20)
        for path in (a, b):
            self.assertEqual([f.name for f in path.parent.iterdir() if f.name.endswith(('-wal', '-shm'))], [])

    def test_the_live_database_is_only_read(self):
        before = (self.m.LIVE.read_bytes(), os.stat(self.m.LIVE).st_mtime_ns)
        self.copy(10), self.copy(20), self.copy(30)
        self.after(30)
        self.assertEqual((self.m.LIVE.read_bytes(), os.stat(self.m.LIVE).st_mtime_ns), before)

    # ---- what it says
    def test_every_run_leaves_a_line(self):
        self.copy(10), self.copy(20)
        self.update(25)
        self.after(25)
        self.copy(30)
        self.after(30)
        self.copy(40, status='FAILED')
        self.after(40)
        self.assertEqual([(x['update'], len(x['removed'])) for x in self.receipts()], [(name_of(25), 0), (name_of(30), 1), (name_of(40), 0)])
        self.assertEqual(stat.S_IMODE(os.stat(self.m.RECEIPTS).st_mode), 0o600)

    def test_a_copy_that_is_set_aside_is_not_said_to_be_missing(self):
        self.copy(10), self.copy(20)
        c = self.copy(30)
        Path(f'{c}-journal').write_bytes(b'x' * 10)
        self.assertIn('is set aside (has its own journal)', self.after(30)['outcome'])

    def test_listing_changes_nothing(self):
        for age in (10, 20, 30):
            self.copy(age)
        before = self.tree()
        out = self.listing()
        self.brief()
        self.assertEqual(self.tree(), before)
        self.assertEqual([line.split()[0] for line in out], ['go-live', 'go-live', 'goes'])
        self.assertTrue(all('not checked' in line for line in out))

    def test_the_brief_line_counts_the_copy_that_may_be_made_and_names_what_goes(self):
        self.assertIn('none goes', self.brief())
        self.copy(10)
        self.assertIn('none goes', self.brief())
        a = self.copy(20)
        self.assertIn('makes another, this goes: 2026-11-20-work/backups/activation-10', self.brief())
        self.copy(30)
        self.assertIn('these go: 2026-11-20-work/backups/activation-20, 2026-11-20-work/backups/activation-10', self.brief())
        (a.parent / 'opencode.db.keep').write_text('x')
        self.assertIn('this goes: 2026-11-20-work/backups/activation-10', self.brief())
        for age in (40, 50, 60, 70):
            self.copy(age)
        self.assertIn('none will', self.brief())

    def test_the_brief_line_says_when_the_last_run_removed_nothing_for_a_reason(self):
        self.copy(10), self.copy(20), self.copy(30, table='renamed')
        self.after(30)
        self.assertIn('last time: the copy this update made is not sound (it holds no sessions)', self.brief())
        self.update(40)
        self.after(40)
        self.assertNotIn('last time', self.brief())

    def test_by_hand_needs_the_users_words(self):
        made = [self.copy(age) for age in (10, 20, 30)]
        command = [sys.executable, '-I', '-B', str(TOOL), 'prune']
        env = {**os.environ, 'HOME': str(self.home)}
        for extra in ([], ['--authorize', 'me']):
            self.assertNotEqual(subprocess.run(command + extra, env=env, capture_output=True).returncode, 0)
            self.assertEqual(self.there(*made), [True] * 3)
        self.assertEqual(subprocess.run(command + ['--authorize', 'user:yes'], env=env, capture_output=True).returncode, 0)
        self.assertEqual(self.there(*made), [False, True, True])

    def test_the_numbers(self):
        module = load(self.home)
        self.assertEqual((module.KEEP, module.LIMIT, module.SETTLE), (2, 4, 120))
        self.assertEqual(module.LINK, self.home / '.local/opt/ocsvc-copies/db_copies.py')

    def test_the_hour_a_clock_change_repeats(self):
        old = os.environ.get('TZ')
        os.environ['TZ'] = 'America/Los_Angeles'
        time.tzset()
        try:
            first, second = datetime(2026, 11, 1, 1, 30, fold=0).timestamp(), datetime(2026, 11, 1, 1, 30, fold=1).timestamp()
            self.assertEqual(second - first, 3600)
            self.assertEqual(self.m.began('update-20261101T013000', first + 60), first)
            self.assertEqual(self.m.began('update-20261101T013000', second + 60), second)
            self.assertIsNone(self.m.began('update-20261101T013000', first - 60))
        finally:
            if old is None:
                del os.environ['TZ']
            else:
                os.environ['TZ'] = old
            time.tzset()


if __name__ == '__main__':
    unittest.main(verbosity=1)
