"""The installed applications, and what the desktop's own key combinations do."""
import json
import os
import re
import subprocess
import sys
import threading
import time

SYSTEM_PLACES = ('/usr/share/', '/usr/local/share/', '/var/lib/snapd/', '/var/lib/flatpak/', '/snap/', '/opt/')
_known = {'apps_at': -1e9, 'apps': [], 'keys_at': -1e9, 'keys': {}}
_lock = threading.Lock()


def child(code, seconds=10):
    """What a small program of Gio's prints (in a process of its own: a bad .desktop file or schema ends only that)."""
    try:
        return json.loads(subprocess.run([sys.executable, '-I', '-B', '-c', code], capture_output=True, text=True, timeout=seconds).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


APPS = '''
import json, locale
try: locale.setlocale(locale.LC_ALL, '')
except locale.Error: pass
from gi.repository import Gio
out = []
for a in Gio.AppInfo.get_all():
    if a.should_show():
        out.append({'id': a.get_id() or '', 'name': a.get_display_name() or '', 'plain': a.get_string('Name') or '', 'key': (a.get_startup_wm_class() or (a.get_id() or '').removesuffix('.desktop')).lower(),
                    'exec': (a.get_executable() or '').rsplit('/', 1)[-1].lower(), 'line': a.get_commandline() or '', 'file': a.get_filename() or '', 'kinds': [k for k in (a.get_categories() or '').split(';') if k]})
print(json.dumps(out))
'''


def every_application():
    """[{'id', 'name', 'plain', 'key', 'exec', 'line', 'file', 'kinds', 'own'}]; `own`: its menu file lies where this user (and so an agent) can write."""
    return [{**a, 'own': not os.path.realpath(a['file']).startswith(SYSTEM_PLACES)} for a in child(APPS) or []]


def applications(name):
    """Those of exactly that name or id, else those that begin with it."""
    every, low = every_application(), name.lower().removesuffix('.desktop')
    ids = [a for a in every if low == a['id'].lower().removesuffix('.desktop')]
    exact = [a for a in every if low in (a['name'].lower(), a['plain'].lower(), a['key'], a['exec'])]
    start_of = [a for a in every if a['name'].lower().startswith(low) or a['plain'].lower().startswith(low)]
    return list({a['id']: a for a in ids or exact or start_of}.values())


def called(name):
    """Applications of exactly that name, as the desktop shows it at its icon."""
    with _lock:
        if time.monotonic() - _known['apps_at'] > 600:
            _known.update(apps_at=time.monotonic(), apps=every_application())
        low = name.strip().lower()
        return [a for a in _known['apps'] if low and low in (a['name'].lower(), a['plain'].lower())]


def kinds_of(w):
    """The categories the installed applications give a window's application."""
    with _lock:
        if time.monotonic() - _known['apps_at'] > 600:
            _known.update(apps_at=time.monotonic(), apps=every_application())
        said = {c.lower() for c in w['classes']}
        return [k for a in _known['apps'] if said & {a['key'], a['id'].lower().removesuffix('.desktop'), a['exec']} for k in a['kinds']]


def start(app, s):
    """Starts an application outside of this program's own service: it must not end with it. '' when it was started."""
    try:
        told = subprocess.run(['/usr/bin/systemctl', '--user', 'show-environment'], capture_output=True, text=True, timeout=5).stdout
        session = dict(line.split('=', 1) for line in told.splitlines() if '=' in line)
    except (OSError, subprocess.SubprocessError):
        session = {}
    env = {**{k: v for k, v in os.environ.items() if k in ('HOME', 'PATH', 'LANG', 'USER', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')}, **session, 'DISPLAY': s.name, **({'XAUTHORITY': s.auth} if s.auth else {})}
    run = ['/usr/bin/gio', 'launch', app['file']]
    if os.environ.get('OPENCODE_DESKTOP_SCOPE', '1') == '1':
        run = ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect', '--slice=app.slice', f'--unit=app-opencode-{re.sub("[^A-Za-z0-9_.]", "_", app["id"])[:60]}-{os.getpid()}-{int(time.time())}', *run]
    try:
        # Its output goes nowhere: a pipe would stay open as long as the application runs.
        done = subprocess.run(run, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, env=env, start_new_session=True)
    except subprocess.TimeoutExpired:
        return ''
    except OSError as failure:
        return str(failure)
    return '' if done.returncode == 0 else f'it ended at once (exit {done.returncode})'


KEYS = '''
import json
from gi.repository import Gio
source, out = Gio.SettingsSchemaSource.get_default(), []
for name in source.list_schemas(True)[0]:
    if not (name in ('org.gnome.desktop.wm.keybindings', 'org.gnome.shell.keybindings', 'org.gnome.mutter.keybindings', 'org.gnome.settings-daemon.plugins.media-keys') or name.startswith('org.gnome.shell.extensions.')):
        continue
    try:
        settings = Gio.Settings.new(name)
        for key in settings.list_keys():
            value = settings.get_value(key)
            if value.get_type_string() in ('s', 'as') and key != 'custom-keybindings':
                out += [(key, v) for v in ([value.unpack()] if value.get_type_string() == 's' else value.unpack())]
        if name.endswith('media-keys'):
            for path in settings.get_strv('custom-keybindings'):
                out.append(('custom-keybindings', Gio.Settings.new_with_path(name + '.custom-keybinding', path).get_string('binding')))
    except Exception:
        continue
print(json.dumps(out))
'''
MODS = {'super': 'super', 'meta': 'super', 'alt': 'alt', 'mod1': 'alt', 'control': 'control', 'ctrl': 'control', 'ctl': 'control', 'primary': 'control', 'shift': 'shift'}


def accelerator(text):
    """({'super', …}, 'up') of "<Super>Up"; None when it is none."""
    found = re.fullmatch(r'((?:<[A-Za-z0-9]+>)*)([A-Za-z0-9_]+)', text.strip())
    if not found:
        return None
    mods = [m.lower() for m in re.findall(r'<([A-Za-z0-9]+)>', found[1])]
    if any(m not in MODS for m in mods) or (not mods and not re.fullmatch(r'F\d{1,2}|Print|Menu|XF86\w+', found[2])):
        return None
    last = {'above_tab': 'grave', 'prior': 'page_up', 'next': 'page_down'}.get(found[2].lower(), found[2].lower())
    return frozenset(MODS[m] for m in mods), last


def bound(mods, last):
    """What the desktop does on that combination (the names of its settings), read again every minute."""
    with _lock:
        if time.monotonic() - _known['keys_at'] > 60:
            table = {}
            for name, text in child(KEYS) or []:
                one = accelerator(text)
                if one:
                    table.setdefault(one, []).append(name)
            _known.update(keys_at=time.monotonic(), keys=table)
        return _known['keys'].get((frozenset(mods), last.lower()), [])
