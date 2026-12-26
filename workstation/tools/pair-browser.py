#!/usr/bin/env python3
"""Pair the agent browser (tier1-browser 0.4.43+) on this machine: its own Chrome profile with BrowserSkill loaded and
authorized for the isolated BrowserSkill daemon, and the paired instance id written into the MCP definition.

  python3 -I tools/pair-browser.py [--check]

The agent browser runs in a private Chrome profile (BROWSER_AGENT_CHROME_DIR), never in your own Chrome profiles. That
profile is a browser profile, so the snapshot does not carry it: on a new machine it starts empty, and tier1-browser
refuses every page (AUDIO_BROWSER_BINDING_UNQUALIFIED) until BROWSER_AGENT_AUDIO_INSTANCE names the one BrowserSkill
instance that connected from it. Steps (each one is skipped when it is already true):
  0. The agent state directory exists, owned by you, mode 0700 (the audio units and the isolated daemon refuse any
     other mode). Start the private display and window manager, and start the isolated audio/daemon units when their checks fail.
  1. Load unpacked: Chrome's own Developer mode flow on a private Xvfb display (nothing appears on your screen), so
     Chrome records the extension persistently in the agent profile; then a headless start verifies it stays loaded.
  2. The profile carries the name the configuration requires (BROWSER_AGENT_PROFILE_NAME); Chrome names a new
     profile itself ("Your Chrome"), so the name is written while Chrome is stopped.
  3. Authorize: the release's own one-shot step (<release>/deploy/pair-browser.py, `bsk daemon pair` handed to the
     extension over a private debug pipe) so the extension may connect to the isolated daemon.
  4. Pin: the release's own launch path starts the profile, exactly one qualified BrowserSkill row must connect to the
     isolated BSK daemon, it is pinned (audio-binding.json; a pin left from an earlier profile or daemon is moved aside
     to audio-binding.json.stale-<time>) and its audio process boundary is checked; the id then replaces the previous
     BROWSER_AGENT_AUDIO_INSTANCE value in ~/.config/opencode/opencode.jsonc (exactly once, after a backup; a running
     OpenCode reloads its plugins and MCP servers on that edit). If pinning fails, the Chrome it started is stopped.
Run it after install.sh, logged in to the desktop session (the agent browser opens a window there). While the agent
browser is running and not verifiably paired, nothing is changed: close its window first.

--check changes nothing. It compares the files (extension recorded in the profile, pin == configured id) and, when the
agent browser is connected, qualifies the binding live with the release's own read-only checks. Exit 0: paired and
verified live; 2: the files agree but no agent browser is running, so the live state is unverified; 1: not paired, or
a live check refused (its code is printed).
"""
import argparse, json, os, re, signal, socket, subprocess, sys, time
from pathlib import Path

HOME = Path.home()
CONFIG = HOME / '.config/opencode/opencode.jsonc'
HELPERS = Path(__file__).resolve().parent / 'browser'
UNITS = ('opencode-browser-audio-pipewire.service', 'opencode-browser-audio-policy.service',
         'opencode-browser-audio-pulse.service', 'opencode-browser-isolated-bsk.service')
DISPLAY_UNITS = ('opencode-browser-private-display.service', 'opencode-browser-private-wm.service')

# Read-only qualification with the configured environment (instance included). Prints one JSON line.
QUALIFY = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import server as m
def out(**k): print(json.dumps(k)); sys.exit(0)
try:
    m.require_audio_boundary('managed'); m.require_isolated_bsk()
    if sys.argv[2] == 'boundary': out(live='boundary-ok')
    m.profile_identity('managed')
    rows = m.connected()
    if not rows: out(live='unverified', why='no agent browser is connected to the isolated daemon')
    mine = m.isolated_browser_rows(rows)
    pinned = (m.pins().get('managed') or {}).get('instance_id')
    if len(mine) != 1 or pinned != m.AUDIO_BROWSER_INSTANCE:
        out(live='refused', code='BINDING_MISMATCH', why=f'{len(mine)} connected rows match the configured instance; pin {"matches" if pinned == m.AUDIO_BROWSER_INSTANCE else "differs"}')
    m.require_audio_boundary('managed', process=True)
    out(live='verified', instance=pinned)
except m.Refused as e:
    out(live='refused', code=e.code, why=str(e)[:300])
'''

PIN = r'''
import json, os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import server as m
m.require_audio_boundary('managed'); m.require_isolated_bsk(); m.profile_identity('managed')
qualified = lambda: [r for r in m.connected() if r.get('extension_version') == m.REQUIRED_EXTENSION_VERSION]
rows = qualified()
if rows:
    print(json.dumps({'status': 'NOT_QUALIFIED', 'why': 'a browser is already connected', 'rows': len(rows)})); sys.exit(1)
m.launch_profile('managed')
deadline = time.monotonic() + m.CONNECT_WAIT
while time.monotonic() < deadline and not rows:
    time.sleep(0.3)
    rows = qualified()
if len(rows) != 1:
    print(json.dumps({'status': 'NOT_QUALIFIED', 'rows': len(rows)})); sys.exit(1)
instance = rows[0].get('instance_id') or rows[0].get('id')
moved = None
old = (m.pins().get('managed') or {}).get('instance_id')
if old and old != instance:
    # The pin names an instance of an earlier profile or daemon. The profile was just re-qualified (profile_identity),
    # authorized by the release's pairing step and this launched Chrome connected exactly one qualified row.
    moved = m.binding_path().with_name(m.binding_path().name + '.stale-' + time.strftime('%Y%m%d%H%M%S'))
    os.rename(m.binding_path(), moved)
m.AUDIO_BROWSER_INSTANCE = instance
assert m.ensure_connected('managed') == instance
m.require_audio_boundary('managed', process=True)
print(json.dumps({'status': 'PINNED', 'instance': instance, 'extension_version': rows[0].get('extension_version'),
                  'stale_binding_moved_to': str(moved) if moved else None}))
'''


def definition(text):
    """The agent browser's server definition: its environment object and the release directory (cwd). The server is
    "web" since Core 5.38 (MCP names that say what they are); configs from before that call it "tier1-browser"."""
    found = [text.find(f'"{name}": {{') for name in ('web', 'tier1-browser')]
    found = [i for i in found if i >= 0 and '"BROWSER_AGENT_CHROME_DIR"' in text[i:i + 6000]]
    if not found:
        raise SystemExit('no agent browser server ("web" or "tier1-browser") with BROWSER_AGENT_CHROME_DIR in opencode.jsonc')
    start = found[0]
    env_at = text.index('"environment": {', start)
    depth, i = 0, text.index('{', env_at)
    for j in range(i, len(text)):
        depth += {'{': 1, '}': -1}.get(text[j], 0)
        if depth == 0:
            break
    env = json.loads(re.sub(r',(\s*})', r'\1', text[i:j + 1]))
    cwd = re.search(r'"cwd":\s*"([^"]+)"', text[start:env_at]).group(1)
    return env, Path(cwd)


def state_dir(env):
    return Path(env.get('BROWSER_AGENT_STATE') or HOME / '.local/state/opencode-browser-agent')


def extension_loaded(env):
    prefs = Path(env['BROWSER_AGENT_CHROME_DIR']) / env.get('BROWSER_AGENT_PROFILE_DIR', 'Default') / 'Preferences'
    try:
        settings = json.loads(prefs.read_text()).get('extensions', {}).get('settings', {})
    except (OSError, ValueError):
        return False
    entry = settings.get(env['BROWSER_AGENT_EXTENSION_ID'], {})
    return entry.get('path') == env['BROWSER_AGENT_EXTENSION_PATH']


def pinned(env):
    try:
        binding = json.loads((state_dir(env) / 'audio-binding.json').read_text())
    except (OSError, ValueError):
        return None
    return binding.get('instance_id') if binding.get('extension_id') == env['BROWSER_AGENT_EXTENSION_ID'] else None


def child_env(env, with_instance):
    e = {k: v for k, v in os.environ.items() if not k.startswith('BROWSER_AGENT_')}
    e.update({k: v for k, v in env.items() if with_instance or k != 'BROWSER_AGENT_AUDIO_INSTANCE'})
    return e


def release_child(release, env, code, *args, with_instance=False, timeout=180):
    """Run code (or, given a Path, that release script) with the release's server module and the configured
    environment; returns (rc, last stdout line as JSON or None, stderr)."""
    argv = ['/usr/bin/python3', '-I', '-B', str(code)] if isinstance(code, Path) else \
        ['/usr/bin/python3', '-I', '-c', code, str(release), *args]
    out = subprocess.run(argv, env=child_env(env, with_instance),
                         cwd=str(release), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    lines = out.stdout.strip().splitlines()
    try:
        last = json.loads(lines[-1]) if lines else None
    except ValueError:
        last = None
    return out.returncode, last, out.stderr.strip()


def qualify(release, env, what='binding'):
    rc, last, err = release_child(release, env, QUALIFY, what, with_instance=True, timeout=120)
    if rc != 0 or not isinstance(last, dict):
        return {'live': 'refused', 'code': 'QUALIFY_FAILED', 'why': err[-300:]}
    return last


def chrome_pid(root):
    """The live Chrome holding the agent profile's lock on this host, or None."""
    try:
        host, pid = os.readlink(root / 'SingletonLock').rsplit('-', 1)
        pid = int(pid)
        if host != socket.gethostname():
            return None
        args = Path('/proc', str(pid), 'cmdline').read_bytes()
    except (OSError, ValueError):
        return None
    return pid if os.fsencode('--user-data-dir=' + str(root.resolve())) in args or b'chrome' in args else None


def stop_launched_chrome(state, root):
    """Stop the agent Chrome the pin step launched: the process named by the adapter's launch receipt, only while its
    start time still matches and it holds this profile (never another Chrome)."""
    try:
        receipt = json.loads((state / 'audio-chrome-owner.json').read_text())
        pid = receipt['pid']
        stat = lambda: Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]
        if stat() != receipt['startticks'] or receipt['chrome_dir'] != str(root.resolve()) or chrome_pid(root) != pid:
            return 'not stopped: the running Chrome is not the one this run launched'
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            time.sleep(0.1)
            if stat() != receipt['startticks']:
                return 'stopped'
        os.kill(pid, signal.SIGKILL)
        return 'killed'
    except (OSError, ValueError, KeyError, IndexError):
        return 'stopped' if chrome_pid(root) is None else 'not stopped: no matching launch receipt'


def ensure_state(env):
    """The agent state directory and the Chrome directory: owned, 0700 (prepare-audio-runtime.py and the isolated daemon
    refuse any other mode; an earlier pair-browser created it 0755)."""
    notes = []
    state, root = state_dir(env), Path(env['BROWSER_AGENT_CHROME_DIR'])
    for d in (state, root):
        if d.is_symlink():
            raise SystemExit(f'STATE_UNSAFE {d} is a symbolic link; nothing was changed')
        if not d.exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            d.mkdir(mode=0o700)
        st = d.stat()
        if st.st_uid != os.getuid():
            raise SystemExit(f'STATE_UNSAFE {d} is not owned by you; nothing was changed')
        if st.st_mode & 0o777 != 0o700:
            d.chmod(0o700)
            notes.append(f'{d}: mode {oct(st.st_mode & 0o777)} -> 0o700')
    return notes


def start_units(units):
    if not subprocess.run(['sh', '-c', 'command -v systemctl'], capture_output=True).stdout:
        return 'systemctl not available'
    r = subprocess.run(['systemctl', '--user', 'start', *units], capture_output=True, text=True, timeout=60)
    return 'started' if r.returncode == 0 else ('start failed: ' + r.stderr.strip()[-300:])


def profile_name(env):
    """Give the agent profile the configured name while Chrome is stopped: Local State's profile inventory (what the
    release checks) and the profile's own Preferences (what Chrome writes back at its next start)."""
    want = env.get('BROWSER_AGENT_PROFILE_NAME')
    if not want:
        return None
    root, pdir = Path(env['BROWSER_AGENT_CHROME_DIR']), env.get('BROWSER_AGENT_PROFILE_DIR', 'Default')
    local, prefs = root / 'Local State', root / pdir / 'Preferences'
    changed = []
    for path, edit in ((local, lambda d: d.setdefault('profile', {}).setdefault('info_cache', {}).setdefault(pdir, {})),
                       (prefs, lambda d: d.setdefault('profile', {}))):
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        entry = edit(data)
        if entry.get('name') == want:
            continue
        entry['name'] = want
        entry['is_using_default_name' if path == local else 'using_default_name'] = False
        tmp = path.with_name(path.name + '.pair-browser-new')
        tmp.write_text(json.dumps(data, separators=(',', ':')))
        tmp.chmod(path.stat().st_mode & 0o777)
        tmp.replace(path)
        changed.append(path.name)
    return changed


def helper(env, mode):
    if mode == 'gui':  # the GUI wrapper runs the same helper on a private display
        args = ['dbus-run-session', '--', '/usr/bin/python3', '-B', str(HELPERS / 'install_isolated_extension_gui.py'),
                env['BROWSER_AGENT_CHROME_DIR'], env['BROWSER_AGENT_EXTENSION_PATH'], env['BROWSER_AGENT_EXTENSION_ID']]
    else:
        args = [str(HOME / '.local/bin/node'), str(HELPERS / 'install_isolated_extension.mjs'), '/usr/bin/google-chrome',
                env['BROWSER_AGENT_CHROME_DIR'], env.get('BROWSER_AGENT_PROFILE_DIR', 'Default'),
                env['BROWSER_AGENT_EXTENSION_PATH'], env['BROWSER_AGENT_EXTENSION_ID'], mode]
    out = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=240)
    lines = out.stdout.strip().splitlines()
    return out.returncode == 0, (lines[-1] if lines else out.stderr.strip()[-400:])


def report(state, rc):
    print(json.dumps(state, indent=1))
    return rc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    text = CONFIG.read_text()
    env, release = definition(text)
    configured = env.get('BROWSER_AGENT_AUDIO_INSTANCE')
    root = Path(env['BROWSER_AGENT_CHROME_DIR'])
    state = {'release': release.name, 'extension_loaded': extension_loaded(env), 'pinned_instance': pinned(env),
             'configured_instance': configured}
    state['files_consistent'] = bool(state['extension_loaded'] and state['pinned_instance']
                                     and state['pinned_instance'] == configured)
    if a.check:
        live = qualify(release, env) if state_dir(env).is_dir() else {'live': 'refused', 'code': 'NO_STATE'}
        state.update(live=live, paired=live['live'] == 'verified')
        if state['files_consistent'] and live['live'] == 'unverified':
            state['note'] = 'files consistent, live state unverified (' + live.get('why', '') + ')'
            return report(state, 2)
        return report(state, 0 if state['paired'] else 1)

    notes = ensure_state(env)
    live = qualify(release, env)
    if live['live'] == 'verified':
        state.update(live=live, paired=True, notes=notes)
        return report(state, 0)
    pid = chrome_pid(root)
    if pid:
        print(f'AGENT_CHROME_RUNNING the agent Chrome (pid {pid}) has the profile open, and the live check says: '
              f'{live.get("code") or live["live"]}: {live.get("why", "")}\n'
              'Nothing was changed. Pairing loads, authorizes and pins the extension with that profile closed '
              '(a second Chrome on the same profile only hands over to the running one, which shows up as '
              'EXTENSION_NOT_PERSISTED / "Target.getTargets timed out"). Close the agent Chrome window (or end that '
              'process), then run this again.')
        return 1
    if live.get('code') in ('AUDIO_PROCESS_ISOLATION_UNQUALIFIED', 'AUDIO_BSK_ISOLATION_UNQUALIFIED', 'QUALIFY_FAILED'):
        notes.append('audio units: ' + start_units(UNITS))
        for _ in range(40):
            boundary = qualify(release, env, 'boundary')
            if boundary['live'] == 'boundary-ok':
                break
            time.sleep(0.5)
        else:
            print('AUDIO_BOUNDARY_UNAVAILABLE', boundary.get('code'), boundary.get('why', ''))
            print('check: systemctl --user status ' + ' '.join(UNITS))
            return 1

    display = start_units(DISPLAY_UNITS)
    if display != 'started':
        print('PRIVATE_DISPLAY_UNAVAILABLE', display)
        return 1

    if not state['extension_loaded']:
        ok, detail = helper(env, 'gui')
        if not ok:
            print('LOAD_UNPACKED_FAILED', detail); return 1
    ok, detail = helper(env, 'verify')
    if not ok:
        print('EXTENSION_NOT_PERSISTED', detail)
        print('The extension did not start in a headless start of the agent profile. If an agent Chrome was opened '
              'meanwhile, close it and run this again.')
        return 1
    named = profile_name(env)
    if named:
        notes.append('profile named ' + repr(env['BROWSER_AGENT_PROFILE_NAME']) + ' in ' + ', '.join(named))

    def pin(final=True):
        rc, last, err = release_child(release, env, PIN, timeout=240)
        if rc == 0 and isinstance(last, dict) and last.get('status') == 'PINNED':
            return last
        last = last if isinstance(last, dict) else {}
        stopped = stop_launched_chrome(state_dir(env), root)
        if final or last.get('rows') != 0:
            print('PIN_FAILED', json.dumps(last) if last else '', err[-1500:])
            print('launched agent Chrome:', stopped)
            if notes:
                print('notes:', json.dumps(notes))
        else:
            notes.append(f'pinned instance did not connect (launched Chrome {stopped}); re-authorizing')
        return last

    last = None
    if state['files_consistent']:
        # Already authorized and pinned by its files: start it the release's way and check it connects as pinned.
        last = pin(final=False)
        if last.get('status') != 'PINNED' and not (last.get('status') == 'NOT_QUALIFIED' and last.get('rows') == 0):
            return 1
    if not last or last.get('status') != 'PINNED':
        rc, auth, err = release_child(release, env, release / 'deploy/pair-browser.py', timeout=240)
        if rc != 0 or not isinstance(auth, dict) or auth.get('status') != 'PAIRED_PRIVATE_PIPE':
            print('AUTHORIZATION_FAILED', err[-400:] or json.dumps(auth))
            if notes:
                print('notes:', json.dumps(notes))
            return 1
        notes.append('authorized by ' + release.name + '/deploy/pair-browser.py')
        last = pin()
        if last.get('status') != 'PINNED':
            return 1
    instance = last['instance']
    if last.get('stale_binding_moved_to'):
        notes.append('stale pin moved to ' + last['stale_binding_moved_to'])

    old = f'"BROWSER_AGENT_AUDIO_INSTANCE": "{configured}"'
    if configured != instance:
        text = CONFIG.read_text()
        if text.count(old) != 1:
            print('CONFIG_INSTANCE_NOT_EXACTLY_ONCE'); return 1
        backup = CONFIG.with_name(CONFIG.name + '.before-pair-browser-' + time.strftime('%Y%m%d%H%M%S'))
        backup.write_text(text); backup.chmod(0o600)
        tmp = CONFIG.with_name(CONFIG.name + '.pair-browser-new')
        tmp.write_text(text.replace(old, f'"BROWSER_AGENT_AUDIO_INSTANCE": "{instance}"'))
        tmp.chmod(CONFIG.stat().st_mode & 0o777); tmp.replace(CONFIG)
    print(json.dumps({'status': 'PAIRED', 'instance': instance, 'config_changed': configured != instance,
                      'notes': notes}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
