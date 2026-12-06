#!/usr/bin/env python3
"""ocsvc-update — detached, drain-gated runner for OpenCode release activation.

Why this exists (continuation of docs/self-update-safety.md): the activation
scripts in release work packages end with an inline `opencode service restart`.
Run from inside a hosted session, that restart kills the calling session AND
the activation subprocess mid-flight, leaving the switch half-done with
uncertain effects. This runner executes OUTSIDE opencode.service (a systemd
transient user unit), so it survives the restart it triggers, and it refuses
to activate without either a drained idle boundary or an explicit
authorization.

Admission barrier: Core from 5.54-safe has PUT /api/admission. Once the drain
has held for --settle seconds the runner closes admission (every client
request that would start or wake a run gets 503: prompts, commands, skills,
synthetic messages, session shell commands, compactions, steering a waiting
message or sending it now, moves, clearing a staged revert, owner task
prompts), reads the number of busy sessions from the same reply and checks
busy() once more behind the closed door. Only then does it run the command.
If something started in between, it opens admission again and drains again
from the start. A command that fails without restarting the server leaves
the barrier to be opened by the runner; a restart clears it by itself, and
it lapses after its time in any case (ADMISSION_TTL).
Core shuts the door first and answers afterwards, so a close whose reply
never came may have left the door shut: the runner then tries once to open
it again and runs nothing; if that fails too, the record says that admission
may stay closed until its time runs out.
Not behind the door (Core 5.54-safe): a plugin loaded into the server wakes
sessions through the plugin API without a check, as the Kernel plugin does
for every message it delivers. One that arrives after the last busy() and
before the restart starts a run that the restart kills.
Busy sessions are the admission reply's `active`, in the drain as well:
sessions running an execution or a user's `!` command, and requests admitted
just before the door closed (closing waits up to 10 s for those, so that
request gets 30 s). /api/session/active lists executions only. Shell
commands a model left running in the background (`background_shells`) are
not waited for, since a dev server would hold every update back; their
number is recorded with the barrier, and the restart ends them.
On an older Core the endpoint answers 404 and the runner behaves as before
(probed 2026-11-03: no maintenance/drain endpoint; a status query races with
newly admitted work):
  - auto activation fails closed: without --authorize the runner drains,
    reports READY_BARRIER_MISSING and exits WITHOUT running the command;
  - --authorize '<text>' records who authorized the activation (established
    pattern: "user:<message>" in activation evidence); with a barrier it is
    still required, and still recorded;
  - the drain requires busy()==None continuously for --settle seconds, so a
    single quiet poll is never enough.

Modes:
  run     --cmd '<json array>' [--id NAME] [--wait SECS] [--settle SECS] [--authorize TEXT]
  status  print the current status record
  busy    one-shot read-only busy() report

Status/log files: ~/.local/state/ocsvc/ (0700/0600). No credentials are ever
written; the service password is read in memory for API calls only.
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
STATE = HOME / '.local/state/ocsvc'
SERVICE = HOME / '.local/state/opencode/service.json'
STATUS = STATE / 'update-status.json'
HISTORY = STATE / 'update-history.jsonl'
UTP_LEDGER = HOME / '.local/state/utp/production-limited/state/ledger.sqlite3'
ENGMEM_JOBS = HOME / '.local/share/engmem-local/engine/accounting/jobs.db'
POLL = 5  # seconds between busy() checks
BARRIER = 'absent: server API has no admission/maintenance endpoint (probed 2026-11-03)'
ADMISSION_TTL = 900  # seconds a closed door stays shut if this runner dies; an activation restarts well inside it


def now():
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


def save_status(record):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE / 'update-status.json.tmp'
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + '\n')
    tmp.chmod(0o600)
    tmp.replace(STATUS)


def read_status():
    try:
        return json.loads(STATUS.read_text())
    except (OSError, ValueError):
        return {'status': 'NO_RECORD'}


def api():
    record = json.loads(SERVICE.read_text())
    url = record.get('url') or f"http://{record.get('hostname', '127.0.0.1')}:{record['port']}"
    token = base64.b64encode(f"opencode:{record['password']}".encode()).decode()
    return url, {'authorization': 'Basic ' + token, 'content-type': 'application/json'}


def call(path, timeout=15, headers=None, method=None, body=None):
    url, base = api()
    request = urllib.request.Request(url + path, headers={**base, **(headers or {})}, method=method,
                                     data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def admission(state, reason=None):
    """Close or open the server's admission. The reply's data, or None on a Core without the endpoint (404)."""
    body = {'state': 'open'} if state == 'open' else {'state': 'closed', 'reason': reason, 'ttl_seconds': ADMISSION_TTL}
    try:
        # Closing answers only after Core has waited, up to 10 s, for requests on their way to a session.
        return call('/api/admission', timeout=30 if state == 'closed' else 15, method='PUT', body=body)['data']
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def sessions_active():
    """How many sessions are busy. The admission reply also counts a user's `!` command and a request on its way to
    a session; /api/session/active, all an older Core has, counts executions only."""
    try:
        return call('/api/admission')['data']['active']
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    return len(call('/api/session/active')['data'])


def busy():
    """Why production is not idle now, or None. Five checks, read-only."""
    try:
        if sessions_active():
            return 'ACTIVE_SESSIONS'
        catalog = call('/api/experimental/runtime/catalog', timeout=40)
        for location in catalog.get('data', catalog)['locations']:
            query = '?' + urllib.parse.urlencode({'location[directory]': location['directory']})
            # A remote (SSH) workspace's directory exists only on its host: without the workspace header the server
            # looks for it locally and answers 500, which kept every drain "unavailable" (2026-11-07).
            scope = {'x-opencode-workspace': location['workspaceID']} if location.get('workspaceID') else None
            where = location['directory']
            if call('/api/form' + query, headers=scope).get('data', []):
                return f'PENDING_FORM:{where}'
            if call('/api/permission/request' + query, headers=scope).get('data', []):
                return f'PENDING_PERMISSION:{where}'
    except urllib.error.HTTPError as error:   # fail closed on a sick API, and say which request failed
        return f'BUSY_CHECK_UNAVAILABLE:HTTP {error.code} {urllib.parse.urlsplit(error.url or "").path}'
    except (OSError, ValueError, KeyError) as error:
        return f'BUSY_CHECK_UNAVAILABLE:{type(error).__name__}'  # fail closed on a sick API
    if UTP_LEDGER.exists():
        try:
            with sqlite3.connect(f'file:{UTP_LEDGER}?mode=ro', uri=True) as db:
                if db.execute('SELECT count(*) FROM pending_claims').fetchone()[0]:
                    return 'UTP_CLAIM_ACTIVE'
        except sqlite3.Error:
            return 'BUSY_CHECK_UNAVAILABLE:utp-ledger'
    if ENGMEM_JOBS.exists():
        try:
            with sqlite3.connect(f'file:{ENGMEM_JOBS}?mode=ro', uri=True) as db:
                if db.execute("SELECT count(*) FROM calls c JOIN jobs j ON j.job_id=c.job_id "
                              "WHERE j.status='ACTIVE' AND c.status IN ('RESERVED','DISPATCHED')").fetchone()[0]:
                    return 'MEMORY_CALL_ACTIVE'
        except sqlite3.Error:
            return 'BUSY_CHECK_UNAVAILABLE:engmem-jobs'
    return None


def own_unit():
    """This runner's transient unit name, so it never counts itself as overlap."""
    try:
        text = Path('/proc/self/cgroup').read_text()
    except OSError:
        return None
    match = re.search(r'ocsvc-update-[A-Za-z0-9@:_.-]*\.service', text)
    return match.group(0) if match else None


def active_update_units():
    out = subprocess.run(['systemctl', '--user', 'list-units', 'ocsvc-update-*.service',
                          '--no-legend', '--plain'], capture_output=True, text=True)
    own = own_unit()
    return [line.split()[0] for line in out.stdout.splitlines()
            if line.strip() and line.split()[0] != own]


def drain(record, deadline, settle, reason):
    """Wait until busy() has stayed None for `settle` seconds, starting from `reason`. False, with the failure
    recorded, when the deadline comes first."""
    clean_since = None
    while reason is not None or clean_since is None or time.monotonic() - clean_since < settle:
        if reason is not None:
            clean_since = None
            record.update(status='WAITING_IDLE', busy=reason, at=now())
            save_status(record)
        elif clean_since is None:
            clean_since = time.monotonic()
            record.update(status='SETTLING', busy=None, at=now())
            save_status(record)
        if time.monotonic() >= deadline:
            record.update(status='FAILED_BUSY_TIMEOUT', busy=reason or 'settle-window-not-reached',
                          at=now(), note='nothing was executed; production untouched')
            save_status(record)
            append_history(record)
            print(f"run: drain failed ({record['busy']}); command NOT executed", file=sys.stderr)
            return False
        time.sleep(min(POLL, max(0.2, deadline - time.monotonic())))
        reason = busy()
    return True


def cmd_run(args):
    try:
        command = json.loads(args.cmd)
        if not isinstance(command, list) or not all(isinstance(x, str) and x for x in command):
            raise ValueError
    except ValueError:
        print('run: --cmd must be a JSON array of non-empty strings', file=sys.stderr)
        return 2
    if args.wait <= 0 or args.settle <= 0:
        print('run: --wait and --settle must be positive; drain cannot be skipped', file=sys.stderr)
        return 2
    running = active_update_units()
    if running:
        save_status({'status': 'REFUSED_OVERLAP', 'at': now(), 'active_units': running})
        print('run: another update is active: ' + ', '.join(running), file=sys.stderr)
        return 2

    record = {'status': 'WAITING_IDLE', 'at': now(), 'id': args.id, 'command': command,
              'wait_deadline_s': args.wait, 'settle_window_s': args.settle,
              'authorization': args.authorize, 'admission_barrier': BARRIER, 'pid': os.getpid()}
    save_status(record)

    deadline = time.monotonic() + args.wait
    if not drain(record, deadline, args.settle, busy()):
        return 1

    if not args.authorize:
        record.update(status='READY_BARRIER_MISSING', busy=None, at=now(),
                      note=('drained, but nobody authorized the activation: command NOT executed. '
                            'Re-run with --authorize to proceed.'))
        save_status(record)
        append_history(record)
        print('run: READY_BARRIER_MISSING — drained but fail-closed; not executed')
        return 0

    # Close the door, then look once more: what the drain saw as idle may have been joined a moment ago.
    barrier = None
    while True:
        try:
            barrier = admission('closed', f'activation {args.id}')
        except (OSError, ValueError, KeyError) as error:
            # The door may be shut all the same: Core closes first, then waits, then answers.
            try:
                admission('open')
                door = 'admission was opened again'
            except (OSError, ValueError, KeyError) as second:
                door = (f'opening it again failed too ({type(second).__name__}): admission may stay closed, and '
                        f'prompts refused with 503, until its time runs out ({ADMISSION_TTL} s at most)')
            # The history line keeps the barrier and drops the note, so the door's state goes into both.
            record.update(status='FAILED', at=now(), admission_barrier=f'close failed ({type(error).__name__}); {door}',
                          note=f'admission could not be closed: {type(error).__name__}; {door}; nothing was executed')
            save_status(record)
            append_history(record)
            return 1
        if barrier is None:
            break  # an older Core: the recorded authorization stands in for the barrier, as before
        reason = 'ACTIVE_SESSIONS' if barrier['active'] else busy()
        if reason is None:
            background = barrier.get('background_shells')
            record['admission_barrier'] = (f"closed at {barrier['closed_at']} with 0 sessions active"
                                           + (f'; {background} background shell command(s) end with the restart'
                                              if background else ''))
            break
        try:
            admission('open')
        except (OSError, ValueError, KeyError):
            pass  # it lapses by itself; a server that is gone has no door to open
        barrier = None
        # The same drain as above, so the record says SETTLING and drops the busy reason once it is quiet again.
        if not drain(record, deadline, args.settle, reason):
            return 1

    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = STATE / f'update-{args.id}.log'
    record.update(status='RUNNING', at=now(), log=str(log))
    save_status(record)
    started = time.monotonic()
    with log.open('ab') as stream:
        stream.write(f'# ocsvc-update {args.id} {now()} authorize={args.authorize!r}\n'.encode())
        stream.flush()
        result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
    if barrier is not None:
        # A command that restarted the server took the barrier with it; one that did not must not leave it shut.
        try:
            admission('open')
        except (OSError, ValueError, KeyError):
            pass
    record.update(status='PASS' if result.returncode == 0 else 'FAILED',
                  exit_code=result.returncode, at=now(),
                  duration_s=round(time.monotonic() - started, 1))
    save_status(record)
    append_history(record)
    print(f"run: {record['status']} (exit {result.returncode}); log: {log}")
    return result.returncode


def append_history(record):
    row = {k: record.get(k) for k in ('at', 'id', 'status', 'busy', 'authorization',
                                      'admission_barrier', 'command', 'exit_code')}
    with HISTORY.open('a') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')


def main():
    parser = argparse.ArgumentParser(prog='ocsvc-update', description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    run = sub.add_parser('run')
    run.add_argument('--cmd', required=True, help='JSON array: the activation command')
    run.add_argument('--id', default=dt.datetime.now().strftime('%Y%m%dT%H%M%S'))
    run.add_argument('--wait', type=int, default=900, help='positive drain deadline seconds')
    run.add_argument('--settle', type=int, default=45, help='continuous-idle window seconds')
    run.add_argument('--authorize', default=None, help='recorded override of the missing barrier')
    sub.add_parser('status')
    sub.add_parser('busy')
    args = parser.parse_args()
    if args.mode == 'run':
        raise SystemExit(cmd_run(args))
    if args.mode == 'status':
        print(json.dumps(read_status(), indent=2, ensure_ascii=False))
    elif args.mode == 'busy':
        reason = busy()
        print('idle' if reason is None else f'busy: {reason}')


if __name__ == '__main__':
    # user-manager units may lack these; the activation command needs dbus
    uid = os.getuid()
    os.environ.setdefault('XDG_RUNTIME_DIR', f'/run/user/{uid}')
    os.environ.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path=/run/user/{uid}/bus')
    main()
