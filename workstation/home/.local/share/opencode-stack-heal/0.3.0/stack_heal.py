#!/usr/bin/env python3
"""Start the stack's own user services that should be up and are not (2026-11-20).

Most units restart themselves (Restart=). Two cases they cannot: systemd gave up after a start limit, and a unit that never
started because something it requires failed at boot (the local model gateway on 2026-11-19: its boot check's folder was
missing, and nothing tried again for hours after the folder was back). Every two minutes this looks at the units below and
starts the ones that are failed, or inactive although they are meant to stay up. It never stops or restarts a running unit.

Left alone: units that are not enabled (switched off on purpose), anything listed in ~/.config/opencode-stack-heal/skip (one
unit name per line), the local model while gaming mode holds the cards.

0.2.0 (2026-11-29, the user: everything the OpenCode Watch and OpenCode need starts by itself and comes back by itself):
units of the desktop session (OpenCode's server, which must have the session's DISPLAY; Sunshine, which streams it) are
wanted by graphical-session.target and looked after only while that session is up; OpenCode's server is never started
while an ocsvc update or a scheduled restart/stop runs (the update owns it then).

0.3.0 (2026-11-29, after a reboot left Sunshine running with no network side: its listener's port was taken at boot,
"Couldn't start http server … address in use", and it does not exit, so systemd saw nothing wrong): Sunshine is also
restarted when it has run for more than a minute and is not listening on its ports (HTTPS 47984 and HTTP 47989).
"""
import fnmatch, json, os, subprocess, sys, time
from pathlib import Path

def _gpu_model_units():
    fallback = ('bonsai.service', 'bonsai-watchdog.service', 'qwen-flash.service', 'qwen-flash-watchdog.service', 'qwen27b.service', 'qwen27b-watchdog.service')
    try:
        data = json.loads(Path('/home/frank/local-inference-production/qwen-models.json').read_text(encoding='utf-8'))
        units = [u for m in data.get('models', {}).values() for u in m.get('units', [])]
        return tuple(dict.fromkeys([*units, *fallback]))
    except Exception:
        return fallback


GPU_MODEL_UNITS = _gpu_model_units()
PATTERNS = ['engmem-local-*.service', 'opencode-*.service', *GPU_MODEL_UNITS, 'agy-native-provider.service',
            'cwk-kernel-socket-link.service', 'utp-*.service', 'p2p-stable-verify.service']
# Not "enabled" themselves (pulled in by a target) but always meant to run.
ALWAYS = ['local-model-switch.service', 'nvidia-compat@18081.service', 'nvidia-compat@18094.service', 'ai-gpu-baseline.service']
NEVER = {'opencode-stack-heal.service'}
# Units of the desktop session: wanted by graphical-session.target, looked after only while that session is up.
SESSION = ['opencode.service', 'app-dev.lizardbyte.app.Sunshine.service']
RUNTIME = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))


def sc(*args):
    return subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=60)


def show(unit):
    out = sc('show', unit, '-p', 'LoadState', '-p', 'ActiveState', '-p', 'UnitFileState', '-p', 'Restart', '-p', 'Type', '-p', 'RemainAfterExit',
             '-p', 'TriggeredBy', '-p', 'WantedBy').stdout
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def session_up():
    return sc('is-active', 'graphical-session.target').stdout.strip() == 'active'


def ocsvc_busy():
    """An ocsvc update runner, or a scheduled restart/stop of the server, exists (or cannot be told: busy)."""
    r = sc('list-units', 'ocsvc-update-*', 'ocsvc-restart-*', 'ocsvc-stop-*', '--all', '--no-legend', '--plain')
    return r.returncode != 0 or any(len(line.split()) > 2 and line.split()[2] in ('active', 'activating', 'deactivating')
                                    for line in r.stdout.splitlines())


def wanted(unit, s):
    """Meant to be up right now?"""
    if unit in NEVER or s.get('LoadState') != 'loaded' or s.get('TriggeredBy'):
        return False  # a timer's or socket's service runs when its trigger says so
    if unit in SESSION:
        if 'graphical-session.target' not in s.get('WantedBy', '').split() or not session_up():
            return False
        if unit == 'opencode.service' and ocsvc_busy():
            return False
        return s.get('Restart') not in ('no', '', None)
    if unit not in ALWAYS and s.get('UnitFileState') != 'enabled':
        return False
    if unit in GPU_MODEL_UNITS and (RUNTIME / 'gpu-mode.gaming').exists():
        return False
    return s.get('Restart') not in ('no', '', None) or s.get('RemainAfterExit') == 'yes' or s.get('Type') == 'oneshot'


SUNSHINE = 'app-dev.lizardbyte.app.Sunshine.service'
SUNSHINE_PORTS = (47984, 47989)


def listening(port):
    """Whether some socket listens on this TCP port (IPv4 or IPv6), from /proc/net (no tools needed)."""
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            f = row.split()
            if len(f) > 3 and f[3] == '0A' and int(f[1].rsplit(':', 1)[1], 16) == port:
                return True
    return False


def sunshine_deaf():
    """Sunshine runs (over a minute), its session is up, yet one of its ports has no listener: it cannot be reached."""
    s = show(SUNSHINE)
    if s.get('ActiveState') != 'active' or not wanted(SUNSHINE, s):
        return False
    since = sc('show', SUNSHINE, '-p', 'ActiveEnterTimestampMonotonic', '--value').stdout.strip()
    try:
        up = time.monotonic() - int(since) / 1e6
    except ValueError:
        return False
    return up > 60 and not all(listening(p) for p in SUNSHINE_PORTS)


def main():
    skip_file = Path.home() / '.config/opencode-stack-heal/skip'
    skip = {line.strip() for line in skip_file.read_text().splitlines() if line.strip() and not line.startswith('#')} if skip_file.exists() else set()
    listed = [line.split()[0] for line in sc('list-unit-files', '--type=service', '--no-legend', '--no-pager').stdout.splitlines() if line.split()]
    units = sorted({u for u in listed if any(fnmatch.fnmatch(u, p) for p in PATTERNS)} | set(ALWAYS) | set(SESSION))
    started = []
    for unit in units:
        if unit in skip:
            continue
        s = show(unit)
        state = s.get('ActiveState')
        if state not in ('failed', 'inactive') or not wanted(unit, s):
            continue
        if s.get('Type') == 'oneshot' and state == 'inactive' and s.get('RemainAfterExit') != 'yes':
            continue  # a one-shot that ran and finished is not down
        if '--dry-run' in sys.argv[1:]:
            started.append({'unit': unit, 'was': state, 'dry_run': True})
            continue
        sc('reset-failed', unit)
        result = sc('start', '--no-block', unit)
        started.append({'unit': unit, 'was': state, 'rc': result.returncode, **({'error': result.stderr.strip()[:200]} if result.returncode else {})})
    if SUNSHINE not in skip and sunshine_deaf():
        if '--dry-run' in sys.argv[1:]:
            started.append({'unit': SUNSHINE, 'was': 'active, not listening', 'dry_run': True})
        else:
            result = sc('restart', '--no-block', SUNSHINE)
            started.append({'unit': SUNSHINE, 'was': 'active, not listening', 'restarted': True, 'rc': result.returncode})
    print(json.dumps({'event': 'stack_heal', 'checked': len(units), 'started': started, 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}), flush=True)


if __name__ == '__main__':
    main()
