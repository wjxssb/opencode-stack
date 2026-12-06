"""The whole way on scratch: the wrapper `ocsvc` (its fixed paths moved into a throwaway HOME, systemd-run and systemctl replaced by two
small scripts) schedules the real runner 1.2 and, beside it, db_copies. The activation makes its copy with the activators' own line."""
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER = '/home/frank/.local/opt/ocsvc-update/releases/1.2-admission-de7dd28c2eadac65/update.py'
ACTIVATE = r'''
import os, shutil, sqlite3, sys, time
from pathlib import Path
H = Path.home(); db = H / '.local/share/opencode/opencode.db'; WP = H / 'opencode/work' / sys.argv[1]
pre = WP / 'backups' / ('activation-' + str(time.time_ns())); pre.mkdir(parents=True, mode=0o700)
for name in ('manifest.json', 'report.md', 'opencode.jsonc'): (pre / name).write_text(name)
if 'no-copy' not in sys.argv:
    connection = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=30); backup = sqlite3.connect(pre / 'opencode.db'); connection.backup(backup); backup.close(); connection.close(); (pre / 'opencode.db').chmod(0o600)
sys.exit(1 if 'fails' in sys.argv else 0)
'''
SYSTEMD_RUN = r'''#!/bin/sh
# runs the command detached, as a transient unit would be, and notes how it was asked for
echo "$@" >> "$HOME/systemd-run.log"
case "$*" in *--unit=ocsvc-copies-*) [ -e "$HOME/copies-unit-fails" ] && exit 1 ;; esac
while [ "$1" != /usr/bin/python3 ]; do shift; done
nohup "$@" >> "$HOME/unit.out" 2>&1 < /dev/null &
'''


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/api/admission':
            return self.reply(200, {'data': {'state': 'open', 'active': 0}})
        if self.path.startswith('/api/experimental/runtime/catalog'):
            return self.reply(200, {'data': {'locations': []}})
        return self.reply(404, {})

    def do_PUT(self):
        self.rfile.read(int(self.headers['content-length']))
        return self.reply(200, {'data': {'state': 'closed', 'closed_at': 1, 'active': 0, 'background_shells': 0}})


class Whole(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='oc-e2e-')
        self.home = Path(self.tmp.name).resolve()
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Api)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        state = self.home / '.local/state/opencode'
        state.mkdir(parents=True)
        (state / 'service.json').write_text(json.dumps({'hostname': '127.0.0.1', 'port': self.server.server_address[1], 'password': 'x'}))
        for name, source in (('ocsvc-update/update.py', RUNNER), ('ocsvc-copies/db_copies.py', os.environ.get('DB_COPIES') or HERE / 'db_copies.py')):
            path = self.home / '.local/opt' / name
            path.parent.mkdir(parents=True)
            path.write_text(Path(source).read_text().replace('SETTLE = 120', 'SETTLE = 1'))
        bin_ = self.home / 'bin'
        bin_.mkdir()
        (bin_ / 'systemd-run').write_text(SYSTEMD_RUN)
        (bin_ / 'systemctl').write_text('#!/bin/sh\nexit 0\n')
        wrapper = Path(os.environ.get('OCSVC') or HERE / 'ocsvc').read_text().replace('/home/frank/', f'{self.home}/')
        (bin_ / 'ocsvc').write_text(wrapper)
        (bin_ / 'ocsvc-before').write_text((HERE / 'ocsvc.base').read_text().replace('/home/frank/', f'{self.home}/'))
        for path in bin_.iterdir():
            path.chmod(0o755)
        self.live = self.home / '.local/share/opencode/opencode.db'
        self.live.parent.mkdir(parents=True)
        db = sqlite3.connect(self.live)
        db.execute('create table session_v2 (id text primary key, title text)')
        db.execute('create table session_message (id text primary key, data text)')
        db.executemany('insert into session_v2 values (?,?)', [(f'ses_{i}', 'x' * 100) for i in range(60)])
        db.executemany('insert into session_message values (?,?)', [(f'msg_{i}', 'x' * 100) for i in range(600)])
        db.commit()
        db.close()
        (self.home / 'activate.py').write_text(ACTIVATE)
        self.env = {'HOME': str(self.home), 'PATH': f'{bin_}:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'XDG_RUNTIME_DIR': str(self.home)}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def ocsvc(self, *args, authorize='user:test', mode='update'):
        command = ['ocsvc', mode, '--wait', '30', '--settle', '1'] + (['--authorize', authorize] if authorize else []) + ['--', sys.executable, str(self.home / 'activate.py'), *args]
        run = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout + run.stderr

    def lines(self, name):
        path = self.home / '.local/state/ocsvc' / name
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if row.get('phase', 'done') == 'done']

    def wait(self, name, count, seconds=60):
        deadline = time.monotonic() + seconds
        while len(self.lines(name)) < count:
            self.assertLess(time.monotonic(), deadline, f'{name} never had {count} lines: ' + (self.home / 'unit.out').read_text()[-800:] if (self.home / 'unit.out').exists() else name)
            time.sleep(0.2)
        return self.lines(name)[-1]

    def copies(self):
        return sorted(p.parent.name for p in (self.home / 'opencode/work').glob('*/backups/*/opencode.db'))

    def test_four_go_lives_leave_two_copies_and_the_rest_leaves_none_behind(self):
        for number in range(1, 5):
            said = self.ocsvc(f'2026-11-2{number}-go-live')
            self.assertIn('runner scheduled', said)
            self.assertIn('database copies: ', said)
            self.assertIn('none goes' if number < 3 else 'this goes: 2026-11-2%d-go-live/backups/activation-' % (number - 2), said)
            self.assertEqual(self.wait('update-history.jsonl', number)['status'], 'PASS')
            entry = self.wait('db-copies.jsonl', number)
            self.assertEqual(len(entry['removed']), 1 if number > 2 else 0, entry)
            self.assertEqual(len(self.copies()), min(number, 2))
            time.sleep(1.1)   # the next update has another id
        newest = sorted((self.home / 'opencode/work').glob('*/backups/*/opencode.db'))
        self.assertEqual([p.parents[2].name for p in newest], ['2026-11-23-go-live', '2026-11-24-go-live'])
        left = self.copies()

        # an update that makes no copy (Memory's, a plugin's), one that fails, a rollback, one nobody authorized
        self.ocsvc('2026-11-25-memory', 'no-copy')
        self.wait('update-history.jsonl', 5)
        self.assertIn('made no copy', self.wait('db-copies.jsonl', 5)['outcome'])
        time.sleep(1.1)
        self.ocsvc('2026-11-26-broken', 'fails')
        self.assertEqual(self.wait('update-history.jsonl', 6)['status'], 'FAILED')
        self.assertIn('FAILED', self.wait('db-copies.jsonl', 6)['outcome'])
        self.assertEqual(len(self.copies()), 3)
        time.sleep(1.1)
        before = (self.home / 'systemd-run.log').read_text().count('--unit=ocsvc-copies-')
        self.ocsvc('2026-11-27-back', mode='update-rollback')
        self.assertEqual(self.wait('update-history.jsonl', 7)['status'], 'PASS')
        self.ocsvc('2026-11-28-nobody', authorize=None)
        self.assertEqual(self.wait('update-history.jsonl', 8)['status'], 'READY_BARRIER_MISSING')
        time.sleep(1)
        self.assertEqual((self.home / 'systemd-run.log').read_text().count('--unit=ocsvc-copies-'), before)
        self.assertEqual(len(self.lines('db-copies.jsonl')), 6)
        self.assertTrue(set(left) <= set(self.copies()))

    def test_the_update_goes_ahead_when_the_step_beside_it_cannot(self):
        (self.home / 'copies-unit-fails').write_text('')
        said = self.ocsvc('2026-11-21-go-live')
        self.assertIn('could not be scheduled; the update is not affected', said)
        self.assertEqual(self.wait('update-history.jsonl', 1)['status'], 'PASS')

    def test_the_update_goes_ahead_without_db_copies_and_with_a_broken_one(self):
        tool = self.home / '.local/opt/ocsvc-copies/db_copies.py'
        tool.write_text('raise SystemExit(3)\n')
        said = self.ocsvc('2026-11-21-go-live')
        self.assertIn('database copies: not counted', said)
        self.assertEqual(self.wait('update-history.jsonl', 1)['status'], 'PASS')
        time.sleep(1.1)
        tool.unlink()
        said = self.ocsvc('2026-11-22-go-live')
        self.assertIn('database copies: not looked after', said)
        self.assertEqual(self.wait('update-history.jsonl', 2)['status'], 'PASS')

    def test_a_caller_that_stops_reading_early_still_sees_it_succeed(self):
        for reader in ('head -1', 'head -2', 'grep -q scheduled', 'true'):
            for _ in range(3):
                (self.home / 'systemd-run.log').unlink(missing_ok=True)
                command = f"set -o pipefail; ocsvc update --wait 30 --settle 1 --authorize user:test -- {sys.executable} {self.home / 'activate.py'} 2026-11-21-go-live no-copy | {reader}; echo ${{PIPESTATUS[0]}}"
                new = subprocess.run(['bash', '-c', command], env=self.env, capture_output=True, text=True, timeout=60).stdout.split()[-1]
                asked = (self.home / 'systemd-run.log').read_text().splitlines()
                self.assertEqual(len([line for line in asked if '--unit=ocsvc-copies-' in line]), 1, reader)
                old = subprocess.run(['bash', '-c', command.replace('ocsvc update', 'ocsvc-before update')], env=self.env, capture_output=True, text=True, timeout=60).stdout.split()[-1]
                self.assertEqual(new, old, reader)

    def test_the_runner_is_started_exactly_as_before(self):
        self.ocsvc('2026-11-21-go-live')
        first = (self.home / 'systemd-run.log').read_text().splitlines()[0]
        self.assertRegex(first, rf'^--user --quiet --collect --unit=ocsvc-update-update-\d+-\d+ -p RuntimeMaxSec=7200 /usr/bin/python3 {self.home}/.local/opt/ocsvc-update/update.py '
                                r'run --id update-\d{8}T\d{6} --wait 30 --settle 1 --authorize user:test --cmd \[')
        self.wait('db-copies.jsonl', 1)


if __name__ == '__main__':
    unittest.main(verbosity=1)
