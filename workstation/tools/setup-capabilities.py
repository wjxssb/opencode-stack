#!/usr/bin/env python3
"""Build, test and switch on the desktop programs' tools (GIMP, Kdenlive, media) on this machine.

  python3 -I tools/setup-capabilities.py [--check] [ID ...]

The capability kernel serves what its own record says (~/.local/share/opencode-capabilities/kernel): which version of a
capability was built, tested and switched on, on this machine. That record belongs to one machine, so the snapshot does
not carry it, and without it OpenCode offers no gimp_* or video_* tools although the programs are installed. This makes
it with the kernel's own commands, from the sources the installed kernel release brings: register, build, test (the
capability's smoke tests really run the program), commit. tools/install.py runs it at the end of an install; run it
again at any time. What is on already in its present version is left alone, and so is what is switched off, unless you
name it (`setup-capabilities.py kdenlive` switches it on again).

GIMP and Kdenlive run as programs in your session, outside the sandbox their tools run in. The kernel asks for a yes to
that; running this command is the yes, and it is recorded as such.

An install from before 2026-12-26 is brought up to date the same way: where an older kernel's registry is still there it
is put aside first (`capctl admission --establish`), which needs every OpenCode started before the update to be closed.

--check changes nothing. Exit 0: everything asked for is on (or switched off); 1: something is not, with the
reason and what to do.
"""
import argparse, json, os, re, subprocess, sys, time
from pathlib import Path

HOME = Path.home()
CONFIG = HOME / '.config/opencode/opencode.jsonc'
MEDIA = HOME / '.local/share/opencode-media'
# what their tests need running: the display their windows open on (never your desktop) and the media gateway
UNITS = ('opencode-browser-private-display.service', 'opencode-browser-private-wm.service', 'opencode-media-gateway.service')
SAID = 'the person who installed opencode-stack ran tools/setup-capabilities.py'
WHY = 'GIMP and Kdenlive are part of this stack: they run as programs in your session (docs/WORKSTATION.md)'


class Stop(Exception):
    pass


def configured(config=CONFIG):
    """(capctl.py, root) of the capability kernel OpenCode loads, from its configuration."""
    try:
        text = config.read_text()
    except OSError as e:
        raise Stop(f'{config} cannot be read: {e.strerror}') from None
    # comment lines out: a kernel that is commented out is not the one loaded
    text = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('//'))
    capctl = re.findall(r'"capctl":\s*"([^"]+/capkit/capctl\.py)"', text)
    if len(set(capctl)) != 1:
        raise Stop(f'{config} names {len(set(capctl))} capability kernels, one is needed')
    root = re.search(r'"root":\s*"([^"]+/opencode-capabilities)"', text)
    if not root:
        raise Stop(f'{config} names no folder for the capability kernel')
    if not Path(capctl[0]).is_file():
        raise Stop(f'{capctl[0]} is not installed (install the component "plugins")')
    return Path(capctl[0]), Path(root.group(1))


def sources(kernel):
    """{id: folder} of what can be built here: what the installed kernel release brings, and the media gateway's own."""
    at = {'gimp': kernel / 'capabilities/gimp', 'kdenlive': kernel / 'capabilities/kdenlive', 'media': MEDIA / 'current/capability/media'}
    return {cid: d.resolve() for cid, d in at.items() if (d / 'capability.json').is_file()}


def lacking(source):
    """The programs a capability needs that are not here."""
    m = json.loads((source / 'capability.json').read_text())
    return [b for b in (m.get('dependencies') or {}).get('binaries') or [] if not Path(b.replace('~', str(HOME), 1)).exists()]


class Kernel:
    def __init__(self, capctl, root):
        self.capctl, self.root = capctl, root

    def __call__(self, *args, timeout=600):
        try:
            p = subprocess.run(['/usr/bin/python3', '-B', str(self.capctl), *map(str, args)], cwd=HOME, text=True, timeout=timeout,
                               capture_output=True, env={**os.environ, 'OPENCODE_CAP_ROOT': str(self.root)})
        except subprocess.TimeoutExpired:
            return {'ok': False, 'error': {'code': 'TIMEOUT', 'message': f'{args[0]} did not finish in {timeout} s'}}
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {'ok': False, 'error': {'code': 'NO_ANSWER', 'message': (p.stdout + p.stderr)[-600:].strip()}}

    def need(self, *args):
        r = self(*args)
        if not r.get('ok'):
            raise Stop(f'{args[0]}: {reason(r)}')
        return r

    def recorded(self):
        """{id: its record}, brought level with the ledger by the command before."""
        self.need('caps')
        try:
            return json.loads((self.root / 'kernel/state.json').read_text())['caps']
        except FileNotFoundError:
            return {}


def reason(r):
    e = r.get('error') if isinstance(r.get('error'), dict) else {}
    failed = [f'{x.get("name")}: {str(x.get("error") or x.get("detail") or x.get("text") or "")[:300]}'
              for x in r.get('results') or r.get('smoke') or [] if isinstance(x, dict) and x.get('ok') is False]
    last = [x.strip() for x in str(e.get('stderr') or '').splitlines() if x.strip()][-1:]  # what the program itself said when it ended
    said = ' '.join(filter(None, [e.get('code'), e.get('message') or (None if e or failed else json.dumps(r)[:600]), *last, *failed]))
    return said + (f' -> {e["next_action"]}' if e.get('next_action') else '')


def put_older_registry_aside(k):
    """An older kernel's registry lets that kernel serve too, so nothing newer is served beside it. A fence without a
    registry behind it (stack-20261225 to stack-20261226-3 carried one) excludes nothing and needs nothing."""
    at = k.root / 'registry.json'
    if at.is_file() or (k.root / 'registry.json.fenced').is_file():
        if not k.need('admission').get('established'):
            k.need('admission', '--establish')


def switch_on(k, cid, source, named=False):
    """Returns (version, what was done)."""
    had = k.recorded().get(cid) or {}
    if had.get('active') and had.get('state') != 'active' and not named:
        return had['active'], 'switched off, left so (name it to switch it on)'
    k.need('register', '--source', source)
    built = k.need('build', '--id', cid, '--source', source, '--first-party')
    ver = built['version']
    now = k.recorded()[cid]
    if now.get('active') == ver and now.get('state') == 'active':
        return ver, 'on already'
    if now['versions'][ver].get('status') not in ('tested', 'retired', 'active'):
        asks = (built.get('tier') or now['versions'][ver].get('tier') or {}).get('asks') or []
        if asks:
            k.need('record', '--id', cid, '--record', json.dumps({
                'kind': 'approval', 'version': ver, 'escalations': [x['kind'] for x in asks], 'asks': asks,
                'reason': WHY, 'approved_via': SAID}))
        k.need('test', '--id', cid, '--version', ver, '--approved-only')
    k.need('commit', '--id', cid, '--version', ver)
    now = k.recorded()[cid]
    if now.get('active') != ver or now.get('state') != 'active':
        raise Stop(f'commit: {ver} is {now.get("state")}, not on')
    return ver, 'on' if not had.get('active') else f'on (was {had["active"]})'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ids', nargs='*', metavar='ID')
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    try:
        capctl, root = configured()
        k = Kernel(capctl, root)
        have = sources(capctl.parent.parent)
        unknown = sorted(set(a.ids) - set(have))
        if unknown:
            raise Stop(f'no source here for {", ".join(unknown)} (there is: {", ".join(have) or "none"})')
        if a.check:
            served, caps = k.need('desired').get('servers') or {}, k.recorded()
        else:
            put_older_registry_aside(k)
            subprocess.run(['systemctl', '--user', 'start', *UNITS], check=False, stderr=subprocess.DEVNULL)
    except Stop as e:
        print(f'capabilities: {e}')
        return 1
    bad = 0
    for cid in a.ids or have:
        gone, began = lacking(have[cid]), time.monotonic()
        if gone:
            print(f'{cid}: left out, {", ".join(gone)} is not installed')
            continue
        if a.check:
            c = caps.get(cid) or {}
            off = c.get('active') and c.get('state') != 'active'
            print(f'{cid}: ' + (f'on ({served[cid]["version"]})' if cid in served else 'switched off' if off else 'not on'))
            bad += cid not in served and not off
            continue
        try:
            ver, what = switch_on(k, cid, have[cid], cid in a.ids)
            print(f'{cid}: {what} ({ver}, {time.monotonic() - began:.0f} s)', flush=True)
        except Stop as e:
            bad += 1
            print(f'{cid}: not on. {e}', flush=True)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
