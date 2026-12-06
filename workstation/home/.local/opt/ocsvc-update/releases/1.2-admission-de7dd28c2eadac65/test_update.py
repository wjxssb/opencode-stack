"""Exercise the patched runner against a fake server: the door is closed before the command, opened after it when the
server is still the same, re-opened and re-drained when something started in between, and left alone on an old Core.

The fake models what Core 5.54-safe reports: `active` in the admission reply (GET and PUT) counts sessions with an
execution, a user's `!` command or a request on its way; /api/session/active counts executions only, so a running
`!` command shows in the first and not in the second. `background_shells` is reported apart and never counted.
PUT closed shuts the door first and answers afterwards (Core waits up to 10 s for requests on their way), so its reply
can come late or not at all with the door already shut (check fix3a-check-2)."""
import importlib.util, json, sys, tempfile, threading, time, types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def load():
    spec = importlib.util.spec_from_file_location('update_patched', Path(__file__).with_name('update.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class Fake:
    def __init__(self, has_admission=True, active_on_first_close=0, shell_reads=0, background_shells=0, close_delay=0, open_fails=False):
        # shell_reads: how many reads of the admission state (GET or PUT closed) still find a user's `!` command running.
        # close_delay: seconds PUT closed takes to answer after it has shut the door. open_fails: PUT open answers 500.
        self.log, self.has_admission, self.closed = [], has_admission, False
        self.pending_active, self.shell_reads, self.background_shells = active_on_first_close, shell_reads, background_shells
        fake = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def reply(self, code, body):
                raw = json.dumps(body).encode()
                try:
                    self.send_response(code); self.send_header('content-type', 'application/json'); self.send_header('content-length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
                except OSError:
                    pass  # the runner stopped waiting for this reply
            def state(self, active):
                counts = {'active': active, 'background_shells': fake.background_shells}
                return {'state': 'closed', 'closed_at': 1, 'expires_at': 2, **counts} if fake.closed else {'state': 'open', **counts}
            def shell(self):
                running = fake.shell_reads > 0
                fake.shell_reads = max(0, fake.shell_reads - 1)
                return int(running)
            def do_GET(self):
                if self.path == '/api/session/active': return self.reply(200, {'data': {}})
                if self.path.startswith('/api/experimental/runtime/catalog'): return self.reply(200, {'data': {'locations': []}})
                if self.path == '/api/admission' and fake.has_admission: return self.reply(200, {'data': self.state(self.shell())})
                self.reply(404, {})
            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers['content-length'])))
                if self.path != '/api/admission' or not fake.has_admission: return self.reply(404, {})
                fake.log.append(body['state'])
                if body['state'] == 'open' and open_fails: return self.reply(500, {})
                fake.closed = body['state'] == 'closed'
                started, fake.pending_active = (fake.pending_active, 0) if fake.closed else (0, fake.pending_active)
                data = self.state(started + (self.shell() if fake.closed else 0))
                if fake.closed: time.sleep(close_delay)
                self.reply(200, {'data': data})
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'

def run(fake, authorize='user:test', speed=1):
    # speed: every request timeout of the runner is divided by it, so 15 s is 1 s and 30 s is 2 s at speed 15.
    module = load()
    tmp = Path(tempfile.mkdtemp(prefix='ocsvc-test-'))
    module.STATE, module.STATUS, module.HISTORY = tmp, tmp / 'update-status.json', tmp / 'update-history.jsonl'
    module.UTP_LEDGER = module.ENGMEM_JOBS = tmp / 'absent'
    module.POLL = 0.2
    module.api = lambda: (fake.url, {'content-type': 'application/json'})
    module.active_update_units = lambda: []
    call = module.call
    module.call = lambda path, timeout=15, **rest: call(path, timeout=timeout / speed, **rest)
    saved = []
    save_status = module.save_status
    module.save_status = lambda record: (saved.append(dict(record)), save_status(record))
    marker = tmp / 'ran'
    args = types.SimpleNamespace(cmd=json.dumps(['touch', str(marker)]), id='t', wait=20, settle=1, authorize=authorize)
    code = module.cmd_run(args)
    history = [json.loads(line) for line in module.HISTORY.read_text().splitlines()]
    return code, marker.exists(), json.loads(module.STATUS.read_text()), history, [(row['status'], row.get('busy')) for row in saved]

def quiet():
    fake = Fake(background_shells=2)
    code, ran, status, history, saved = run(fake)
    assert (code, ran, fake.log) == (0, True, ['closed', 'open']), (code, ran, fake.log)
    assert status['status'] == 'PASS' and status['busy'] is None, status
    assert status['admission_barrier'] == 'closed at 1 with 0 sessions active; 2 background shell command(s) end with the restart', status

def started_behind_the_door():
    """Something started between the drain and the door: the door opens again, the drain starts over, and the record
    says so while it waits and stops saying so once the drain has settled (review item3-stop-5)."""
    fake = Fake(active_on_first_close=1)
    code, ran, status, history, saved = run(fake)
    assert (code, ran, fake.log) == (0, True, ['closed', 'open', 'closed', 'open']), (code, ran, fake.log)
    reopened = saved.index(('WAITING_IDLE', 'ACTIVE_SESSIONS'))
    assert ('SETTLING', None) in saved[reopened:], saved
    assert (status['status'], status['busy'], history[-1]['busy']) == ('PASS', None, None), (status, history[-1])

def user_shell_running():
    """A user's `!` command shows in the admission reply's `active` and not in /api/session/active: the drain waits for
    it with the door open, and closes the door once."""
    fake = Fake(shell_reads=3)
    code, ran, status, history, saved = run(fake)
    assert (code, ran, fake.log) == (0, True, ['closed', 'open']), (code, ran, fake.log)
    assert saved[:2] == [('WAITING_IDLE', None), ('WAITING_IDLE', 'ACTIVE_SESSIONS')], saved
    assert (status['status'], status['busy']) == ('PASS', None), status

def old_core():
    fake = Fake(has_admission=False)
    code, ran, status, history, saved = run(fake)
    assert (code, ran, fake.log) == (0, True, []) and status['admission_barrier'].startswith('absent'), (code, ran, fake.log, status)

def unauthorized():
    fake = Fake()
    code, ran, status, history, saved = run(fake, authorize=None)
    assert (code, ran, fake.log, status['status']) == (0, False, [], 'READY_BARRIER_MISSING'), (code, ran, fake.log, status)

def slow_close():
    """Closing answers after 1.5 s here, as Core does while a request is on its way: longer than the 1 s every other
    request gets at this speed, inside the 2 s that closing gets (30 s in production for Core's 10 s)."""
    fake = Fake(close_delay=1.5)
    code, ran, status, history, saved = run(fake, speed=15)
    assert (code, ran, fake.log) == (0, True, ['closed', 'open']), (code, ran, fake.log, status.get('note'))
    assert (status['status'], status['busy']) == ('PASS', None), status

def close_reply_lost():
    """The door shut and the reply to PUT closed never came in time: the runner opens the door again, runs nothing and
    does not call production untouched; the history line, which keeps no note, says so too (check fix3a-check-2)."""
    fake = Fake(close_delay=3)
    code, ran, status, history, saved = run(fake, speed=15)
    time.sleep(1.5)  # the late reply has been attempted by now; it changes nothing
    assert (code, ran, fake.log, fake.closed) == (1, False, ['closed', 'open'], False), (code, ran, fake.log, fake.closed)
    assert status['note'] == 'admission could not be closed: TimeoutError; admission was opened again; nothing was executed', status['note']
    assert (history[-1]['status'], history[-1]['admission_barrier']) == ('FAILED', 'close failed (TimeoutError); admission was opened again'), history[-1]

def close_reply_lost_and_open_fails():
    """As above, and opening fails too: tried once, and the record says how long the door may stay shut."""
    fake = Fake(close_delay=3, open_fails=True)
    code, ran, status, history, saved = run(fake, speed=15)
    time.sleep(1.5)
    assert (code, ran, fake.log, fake.closed) == (1, False, ['closed', 'open'], True), (code, ran, fake.log, fake.closed)
    door = 'opening it again failed too (HTTPError): admission may stay closed, and prompts refused with 503, until its time runs out (900 s at most)'
    assert status['note'] == f'admission could not be closed: TimeoutError; {door}; nothing was executed', status['note']
    assert (history[-1]['status'], history[-1]['admission_barrier']) == ('FAILED', f'close failed (TimeoutError); {door}'), history[-1]

scenarios = (quiet, started_behind_the_door, user_shell_running, old_core, unauthorized, slow_close, close_reply_lost,
             close_reply_lost_and_open_fails)
failed = []
for scenario in scenarios:
    try:
        scenario()
        print(f'pass {scenario.__name__}')
    except AssertionError as error:
        failed.append(scenario.__name__)
        print(f'FAIL {scenario.__name__}: {error}')
print(f'ocsvc patched runner: {len(scenarios) - len(failed)} of {len(scenarios)} scenarios pass')
sys.exit(1 if failed else 0)
