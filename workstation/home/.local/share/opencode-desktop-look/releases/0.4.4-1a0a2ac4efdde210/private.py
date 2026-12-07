"""What may never be shown or touched: the user's own rules, windows of passwords and private pages, the lock, password dialogs, and what the desktop's
shell draws of other windows. What nothing tells counts as hidden."""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from screen import ODD, Refused, clean

HERE = Path(__file__).resolve().parent
KNOWN, UNKNOWN = 300, 5     # seconds that what is known of a browser window holds, and that "nothing tells" holds

# Windows that are never shown: what they show is a secret, or a password is typed there.
HIDE_APPS = ('keepass', 'bitwarden', '1password', 'enpass', 'protonpass', 'proton pass', 'lastpass', 'dashlane', 'seahorse', 'world.secrets', 'gnome-secrets', 'keeweb', 'nordpass', 'buttercup', 'qtpass', 'gopass',
             'keeper password', 'keeperpassword', 'padloc', 'roboform', 'passbolt', 'authenticator', 'authy', 'otpclient', 'ente auth', 'ente_auth', 'enteauth', 'ente.auth', 'pinentry', 'askpass', 'gcr-prompter', 'polkit', 'kwallet',
             'veracrypt', 'cryptomator', 'tor browser', 'torbrowser', 'mullvad browser', 'mullvadbrowser')
CHROMIUM = re.compile(r'\b(google-chrome|chrome|chromium|chromium-browser|brave|brave-browser|microsoft-edge|msedge|vivaldi|opera|thorium-browser|yandex-browser)\b', re.I)
BROWSER = re.compile(r'\b(firefox|firefox-esr|firefox_firefox|librewolf|waterfox|zen|zen-browser|zen-alpha|floorp|icecat|palemoon|pale moon|seamonkey|epiphany|falkon|qutebrowser|konqueror|midori|duckduckgo|ladybird|nyxt|navigator)\b', re.I)
# Programs that show such words about private pages without being one.
OTHER = re.compile(r'\b(kitty|u?xterm|gnome-terminal|gnome-terminal-server|alacritty|foot|konsole|ghostty|wezterm|tilix|terminator|ptyxis|blackbox|urxvt|rxvt|code|codium|vscodium|cursor|zed|sublime_text|gedit|texteditor|gnome-text-editor|kate|kwrite|emacs|g?vim|neovide'
                   r'|jetbrains-\w+|nautilus|dolphin|thunar|nemo|evince|okular|libreoffice|soffice|obsidian|typora|claude|blender|gimp|eog|vlc|mpv|totem)\b', re.I)
# Their windows do not say that they are private, in no X property; only the accessibility tree does (Chrome, 2026-11-23).
PRIVATE = re.compile(r'incognito|inprivate|private browsing|无痕|隐身|隐私浏览|無痕|隱私瀏覽|隱身|inc[oó]gnit|inkognito|navigation priv[ée]e|navega[cç][aã]o (privada|an[oô]nima)|navegaci[oó]n privada|navigazione anonima'
                     r'|privater modus|privates fenster|プライベート(ブラウジング|ウィンドウ)|シークレット|시크릿|사생활 보호|инкогнито|приватн', re.I)
VAULT = re.compile(r'^\W*(bitwarden|1password|lastpass|dashlane|nordpass|proton ?pass|enpass|keeper (web )?vault|vaultwarden|passbolt|psono|roboform|keepassxc)\b', re.I)
KEYS = {'hide', 'show', 'flash', 'operate'}
LEVELS = ('look', 'click', 'full')


# ---------------------------------------------------------------- the user's own rules
def settings():
    """The user's own rules. A file that is there but cannot be used stops everything: what it hides must not be shown because of a comma."""
    path = Path(os.environ.get('OPENCODE_DESKTOP_SETTINGS') or Path.home() / '.config/opencode/desktop.json')
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b''
    except OSError as failure:
        raise Refused('SETTINGS', f'{path} cannot be read ({failure.strerror}); nothing was captured. Ask the user to look at it.') from failure

    def once(pairs):
        assert len({key for key, _ in pairs}) == len(pairs), 'a key twice'
        return dict(pairs)
    try:
        found = json.loads(raw.decode('utf-8-sig') or '{}', object_pairs_hook=once) if raw.strip() else {}
        assert isinstance(found, dict) and set(found) <= KEYS, f'it knows only {sorted(KEYS)}'
        out = {}
        for key in ('hide', 'show'):
            value = found.get(key, [])
            value = [value] if isinstance(value, str) else value
            assert isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value), f'{key} is a list of words'
            out[key] = [v.strip().lower() for v in value]
        assert isinstance(found.get('flash', True), bool), 'flash is true or false'
        operate = found.get('operate', {})
        assert operate is False or (isinstance(operate, dict) and all(isinstance(k, str) and k.strip() and v in LEVELS for k, v in operate.items())), f'operate is false, or an application and one of {LEVELS} each'
    except (ValueError, AssertionError, RecursionError) as failure:
        raise Refused('SETTINGS', f'{path} cannot be used ({str(failure)[:120]}; it must be like {{"hide": ["…"], "show": ["…"], "flash": true, "operate": {{"…": "full"}}}}); nothing was captured. Ask the user to repair it.') from failure
    return {**out, 'flash': found.get('flash', True), 'operate': operate if operate is False else {k.strip().lower(): v for k, v in operate.items()}, 'stamp': hashlib.sha256(raw).hexdigest()}


def opened(rules, hid=(), off=False, looks=()):
    """What these settings open beyond the defaults (or take back of what was hidden before), in words."""
    out = [f'show {word}' for word in rules['show']]
    if rules['operate'] is not False:
        out += [f'operate {name} = {level}' for name, level in rules['operate'].items() if level != 'look'] + (['operate (it was off)'] if off else [])
        out += [f'no longer only looked at: {name}' for name in sorted(set(looks) - set(rules['operate']))]
    return out + [f'no longer hidden: {word}' for word in sorted(set(hid) - set(rules['hide']))] + ([] if rules['flash'] else ['no border after a look'])


class Own:
    """The user's own rules, as far as they are the user's own: an agent has their shell and could write that file, too. What opens something counts only
    after the user said so, once for each content of the file while this program runs; until then the file can only close."""

    def __init__(self, ask=None):
        self.ask, self.yes, self.no, self.lock = ask, set(), set(), threading.Lock()
        self.hid, self.off, self.looks = self.remembered() if ask else (set(), False, set())

    def rules(self, session='', cancelled=lambda: False, progress=lambda text: None):
        fresh = lambda: {**settings(), 'session': session, 'held': []}
        opens = lambda rules: opened(rules, self.hid, self.off, self.looks)
        rules = fresh()
        if opens(rules) and self.ask and rules['stamp'] not in self.yes:
            if rules['stamp'] not in self.no and self.lock.acquire(blocking=False):
                try:
                    self.confirm(session, rules, opens(rules), cancelled, progress)
                finally:
                    self.lock.release()
                rules = fresh()             # it may have been written meanwhile
            if opens(rules) and rules['stamp'] not in self.yes:
                return {**rules, 'show': [], 'hide': sorted({*rules['hide'], *self.hid}), 'flash': True, 'held': opens(rules),
                        'operate': False if rules['operate'] is False or self.off else {**{k: v for k, v in rules['operate'].items() if v == 'look'}, **{k: 'look' for k in self.looks}}}
        now = (set(rules['hide']), rules['operate'] is False, set() if rules['operate'] is False else {k for k, v in rules['operate'].items() if v == 'look'})
        if now != (self.hid, self.off, self.looks):
            self.hid, self.off, self.looks = now
            if self.ask:
                self.remember()
        return rules

    @staticmethod
    def place():
        return Path(os.environ.get('OPENCODE_DESKTOP_KNOWN') or Path.home() / '.local/state/opencode-desktop/closed.json')

    def remembered(self):
        """What was closed when a server last ran."""
        try:
            got = json.loads(self.place().read_text())
            return {str(w) for w in got['hide']}, bool(got['off']), {str(w) for w in got['looks']}
        except (OSError, ValueError, KeyError, TypeError):
            return set(), False, set()

    def remember(self):
        try:
            path = self.place()
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            new = path.with_name(f'.{path.name}.{os.getpid()}')
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(json.dumps({'hide': sorted(self.hid), 'off': self.off, 'looks': sorted(self.looks)}, ensure_ascii=False))
            os.replace(new, path)
        except OSError as failure:
            print(f'closed.json: {failure}', file=sys.stderr, flush=True)

    def confirm(self, session, rules, opens, cancelled, progress):
        some = '\n'.join(f'· {clean(line, 80)}' for line in opens[:10]) + (f'\n· … {len(opens) - 10}' if len(opens) > 10 else '')
        if chinese():
            message = f'desktop.json 里放开了平时不许的东西，是你自己写的吗？\n{some}\n（agent 也能改这个文件，所以要你亲口确认一次；不确认就当它没写。）'
            choices = [('no', '不是我写的，当它没有'), ('yes', '是我写的，照它办')]
        else:
            message = f'desktop.json opens what is closed by default. Did you write that yourself?\n{some}\n(An agent could change that file, too, so you are asked once; without a yes it does not count.)'
            choices = [('no', 'Not mine: it does not count'), ('yes', 'Mine: it counts')]
        answer = self.ask(session, message, choices, {}, cancelled, progress)
        if answer is not None:          # None: it cannot be asked here
            (self.yes if answer == 'yes' else self.no).add(rules['stamp'])


def chinese():
    return any(os.environ.get(k, '').lower().startswith('zh') for k in ('LC_ALL', 'LC_MESSAGES', 'LANG'))


def words_of(w):
    """(application, or the title where no class is, everything it says), in small letters."""
    said = ' '.join([*w['classes'], w['app']]).strip().lower()
    return said or w['title'].lower(), said + ' ' + w['title'].lower()


def shown_by_rule(w, rules):
    """`show` names applications: what stands in a title (a page decides that) opens nothing."""
    said = ' '.join([*w['classes'], w['app']]).lower()
    return any(p in said for p in rules['show'])


def by_rule(w, rules):
    """Why this window is never shown, by what it says itself; None when it says nothing of the kind."""
    said, both = words_of(w)
    if shown_by_rule(w, rules):
        return None
    if any(p in said for p in HIDE_APPS):
        return 'a password or secrets window'
    browser = CHROMIUM.search(said) or BROWSER.search(said)
    if browser and VAULT.search(w['title']):
        return 'a password or secrets window'
    if PRIVATE.search(w['title']) and not OTHER.search(said):
        return 'a private browsing window'
    if any(p in both for p in rules['hide']):
        return "on the user's own hide list"
    if w.get('unsure') or not (w['classes'] or w['title'] or w['pid'] or w.get('transient') or 'role' not in w):
        return 'a window that cannot be identified'
    return None


# ---------------------------------------------------------------- what the desktop says
def bus(dest, path, method, *args):
    """('said', text), ('absent', '') when there is no such service, ('failed', why) when it or the bus does not answer, ('none', '') without a bus."""
    if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        address = f'/run/user/{os.getuid()}/bus'
        if not os.path.exists(address):
            return 'none', ''
        os.environ['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=' + address
    try:
        done = subprocess.run(['/usr/bin/gdbus', 'call', '--session', '--timeout', '2', '--dest', dest, '--object-path', path, '--method', method, *args], capture_output=True, text=True, timeout=4, env={**os.environ, 'LC_ALL': 'C', 'LANGUAGE': 'C'})
    except FileNotFoundError:
        return 'none', ''
    except (OSError, subprocess.SubprocessError) as failure:
        return 'failed', str(failure)
    if done.returncode == 0:
        return 'said', done.stdout
    gone = ('ServiceUnknown', 'NameHasNoOwner', 'UnknownMethod', 'UnknownObject', 'UnknownInterface', 'InvalidArgs', 'not provided by any')
    return ('absent', '') if any(word in done.stderr for word in gone) else ('failed', done.stderr[-200:])


def locked(gnome):
    """The screen is locked, or does not say. A bus that answers that there is no such service means a desktop without a lock."""
    state, text = bus('org.gnome.ScreenSaver', '/org/gnome/ScreenSaver', 'org.gnome.ScreenSaver.GetActive')
    return 'true' in text if state == 'said' else state == 'failed' or (gnome and state == 'none')


def tree(asked, seconds=5):
    """What the accessibility tree says (a11y.py); {} when there is none, {'late': True} when it did not answer in time."""
    keep = ('HOME', 'PATH', 'LANG', 'LC_ALL', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'AT_SPI_BUS_ADDRESS')
    try:
        done = subprocess.run([sys.executable, '-I', '-B', str(HERE / 'a11y.py'), json.dumps(asked)], capture_output=True, text=True, timeout=seconds, env={k: os.environ[k] for k in keep if k in os.environ})
        told = json.loads(done.stdout)
        return told if isinstance(told, dict) else {}
    except subprocess.TimeoutExpired:
        return {'late': True}
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        return {}


def polkit():
    """The system asks for an administrator's password: polkit's helper runs exactly that long."""
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            try:
                if (entry / 'comm').read_text().strip() == 'polkit-agent-he':      # the kernel keeps 15 letters of polkit-agent-helper-1
                    return True
            except OSError:
                pass
    return False


def shell(names=()):
    """What GNOME Shell shows of its own: {'password', 'named': one of these titles stands in it, 'sure'}. Asked three times, each with more time, before it
    counts as silent: on a busy computer it answers slowly (1.6 s for 169 parts, 2026-11-24)."""
    for seconds in (1.5, 2.5, 4):
        told = tree({'shell': {'names': sorted(names), 'seconds': seconds}}, seconds + 2.5)
        if told.get('known') and told.get('whole'):
            return {'password': bool(told.get('password')), 'named': bool(told.get('named')), 'sure': True}
        if told.get('password') or told.get('named'):
            return {'password': bool(told.get('password')), 'named': bool(told.get('named')), 'sure': False}
    return {'password': False, 'named': False, 'sure': False}


def overview():
    """GNOME's overview (it draws every window small): True, False, or None when nothing tells."""
    state, text = bus('org.gnome.Shell', '/org/gnome/Shell', 'org.freedesktop.DBus.Properties.Get', 'org.gnome.Shell', 'OverviewActive')
    return 'true' in text if state == 'said' else None


def guard(gnome):
    """Refuses while the screen is locked or a password is being asked for, or when nothing tells."""
    if locked(gnome):
        raise Refused('SCREEN_LOCKED', 'The screen is locked (or does not say whether it is): nothing was captured. Ask the user to unlock it, or state that it was not checked by eye.')
    asks = polkit()
    if gnome and not asks:
        told = shell()
        asks = told['password']
        if not asks and not told['sure']:
            raise Refused('UNSURE', 'The desktop does not tell whether a password is being asked for (its accessibility is off, or it does not answer): nothing was captured. Try again in a moment; if it stays so, the user can turn it on: '
                                    'gsettings set org.gnome.desktop.interface toolkit-accessibility true')
    if asks:
        raise Refused('PASSWORD_DIALOG', 'A password dialog is open on the desktop: nothing was captured. Look again when the user has answered it.')


# ---------------------------------------------------------------- which windows are hidden
def beyond(name, title):
    """What the accessible name of a window says beyond its title: '' when it is the same, None when it is another window's. A program says there that a
    window is private, which profile it is of, and (before its own name) that the page plays sound."""
    if name.startswith(title):
        return name[len(title):]
    page, dash, program = title.rpartition(' - ')
    if dash and name.startswith(page + ' - '):
        at = name.rfind(' - ' + program, len(page))
        if at >= 0:
            return name[at + 3 + len(program):]
    return None


def private_words(extra):
    """"(Incognito)", "（无痕模式）", in whatever language: in brackets. A profile's name comes after a dash."""
    return bool(PRIVATE.search(extra)) or extra.strip().startswith(('(', '（', '[', '【')) or (bool(extra.strip()) and not extra.startswith(' - '))


class Secrets:
    """Which windows may never be shown, and why."""

    def __init__(self):
        self.browsers = {}          # (xid, pid) -> (private?, until when that holds)
        self.silent = False         # the last one asked said nothing at all

    def told(self, pid, windows):
        """{xid: True, False or None} for the windows of one browser: private, not, or nothing tells. Every one must be accounted for by the names the
        accessibility tree gives; a name too many or too few, and what is not certain is not known."""
        names = [n for n in (' '.join(n.split()) for n in tree({'frames': [pid]}, 4).get('frames', {}).get(str(pid), [])) if n] if pid else []
        self.silent = not names
        titles = {}
        for w in windows:
            titles.setdefault(' '.join(w['title'].split()), []).append(w['xid'])
        # A private window whose title is just changing: whose it is cannot be said, so nothing can be said of the others either.
        loose = any(PRIVATE.search(n) and all(not title or beyond(n, title) is None for title in titles) for n in names)
        out = {}
        for title, xids in titles.items():
            extras = [e for e in (beyond(n, title) for n in names) if e is not None] if title else []
            secret = [e for e in extras if private_words(e)]
            answer = None if loose or not extras else True if secret and len(secret) == len(extras) >= len(xids) else False if not secret and len(extras) >= len(xids) else None
            out.update({x: answer for x in xids})
        return out

    def browser(self, s, windows):
        """{xid: True, False or None}, asked again only when what is known is too old. A window stays what it is."""
        now, out, again = time.monotonic(), {}, {}
        for w in windows:
            answer, until = self.browsers.get((w['xid'], w['pid']), (None, 0))
            if until > now:
                out[w['xid']] = answer
            else:
                again.setdefault(w['pid'], []).append(w)
        for pid, asked in again.items():
            # All windows of that program, also the ones already known: they must add up.
            mine = [w for w in windows if w['pid'] == pid]
            found = self.told(pid, mine)
            if any(found[w['xid']] is None for w in asked) and not self.silent:
                time.sleep(0.15)            # a title was just changing
                fresh = []
                for w in mine:
                    try:
                        fresh.append({**w, 'title': s.window(w['xid'])['title']})
                    except ODD:
                        continue
                found = {**{w['xid']: None for w in mine}, **self.told(pid, fresh)}
            for w in asked:
                answer = out[w['xid']] = found[w['xid']]
                self.browsers[(w['xid'], pid)] = (answer, time.monotonic() + (UNKNOWN if answer is None else KNOWN))
        return out

    def judge(self, s, windows, rules):
        """{xid: why}."""
        out, browsers, here = {}, [], {w['xid'] for w in windows}
        self.browsers = {key: value for key, value in self.browsers.items() if key[0] in here}
        for w in windows:
            why = by_rule(w, rules)
            if why:
                out[w['xid']] = why
            if CHROMIUM.search(words_of(w)[0]) and w['classes'] and not w['background']:
                browsers.append((w, not why and not shown_by_rule(w, rules)))
        if any(ask for _, ask in browsers):
            private = self.browser(s, [w for w, _ in browsers])
            for w, ask in browsers:
                if ask and private[w['xid']] is not False:
                    out[w['xid']] = 'a private browsing window' if private[w['xid']] else ('a browser window of which nothing tells whether it is private (the desktop\'s accessibility is off or the browser does not answer; the user can turn it on and restart the '
                                                                                         'browser, or allow it in their own settings)')
        # What else a program shows of a private page has no such words: Picture-in-Picture (Chrome's has not even a class), developer tools, page info, its
        # task manager. While one is open, only its certain ordinary windows are shown.
        sure = {w['xid'] for w, _ in browsers if w['xid'] not in out}
        risky = {w['pid'] for w in windows if w['pid'] and 'brows' in out.get(w['xid'], '')}
        closed = {w['pid'] for w in windows if w['pid'] and w['xid'] in out}
        for w in windows:
            if w['xid'] not in out and not w['background']:
                chromium = w['classes'] and CHROMIUM.search(words_of(w)[0])
                ordinary = w['role'] in ('browser', 'pop-up') and w['xid'] in sure if chromium else w['role'] == 'browser'
                if w['pid'] in risky and not shown_by_rule(w, rules) and not ordinary:
                    out[w['xid']] = 'a window of a browser that has a private window open'
                elif w['pid'] in closed and not w['classes']:
                    out[w['xid']] = 'a window of a program that has a window which is not shown to you'
        # A dialog of such a window is one, too, also one that belongs to all windows of its group.
        leaders = {w['leader'] for w in windows if w['xid'] in out and w.get('leader')}
        for w in windows:
            if w['xid'] not in out and w.get('grouped') and w.get('leader') in leaders:
                out[w['xid']] = 'a dialog of a window that is not shown to you'
        for _ in range(6):
            more = {w['xid']: out[w['transient']] for w in windows if w['transient'] in out and w['xid'] not in out}
            if not more:
                break
            out.update(more)
        return out
