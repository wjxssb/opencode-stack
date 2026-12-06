#!/usr/bin/env python3
"""Gap report: what this machine runs that the GitHub snapshot does not capture or install.

  python3 -I tools/gap_report.py [--json OUT] [--repo DIR] [--planned]

--planned counts what components.json declares as captured, before the next snapshot has indexed it: use it to check
a manifest edit. Without it the report compares this machine with the snapshot that is published.

Checks, each gap names the path, unit, image or package and where to fix it:
  units    user and system units (enabled or loaded from /etc or $HOME) and their drop-ins must be captured
  system   /usr/local and /etc files not owned by a package must be captured under system/
  caps     files with Linux capabilities that no package owns must be captured (applied by a manual setcap step)
  docker   local images must be in manifest/docker.json; a tag without a digest is unpinned
  secrets  every {file:...} path in opencode.jsonc must be listed as a secret or state in components.json
  runs     a unit that is part of the setup must not run code that only exists as state (a fresh host has none)
  mounts   host directories that the setup's containers mount from $HOME must be captured, state or a secret
  launch   ~/.local/bin: a link whose target is captured must be captured too, and what a captured launcher script
           runs below $HOME must be captured
  procs    executables and script files of this user's running processes under $HOME must be captured
  apt      packages behind the runtime binaries must be in manifest/apt-packages.txt
  linger   loginctl linger must be on (the installer enables it; this checks the live value)

A gap closes in one of two ways: capture it (components.json paths, system, docker, secrets, apt-packages.txt), or
declare it in components.json "outside" (units, system, docker, paths, apt: glob patterns, each with a note saying why this
setup does not carry it). State, secrets, closure_allow and omitted paths count as handled.

Exit 0 = no gaps, 1 = gaps, 2 = a check could not run. Reads only: it changes nothing.
"""
import argparse, fnmatch, getpass, glob, gzip, json, os, re, shutil, subprocess, sys
from pathlib import Path

HOME = Path.home()
SYSTEM_BIN_DIRS = ('/usr/bin/', '/usr/sbin/', '/bin/', '/sbin/')
# runtime binaries the stack calls directly, whether or not a unit names them
ENABLED = ('enabled', 'enabled-runtime', 'linked', 'linked-runtime')
# base system, vendor repositories and drivers: present before this setup, or installed by their own documented step
APT_BASE = {'coreutils', 'systemd', 'python3-minimal', 'snapd'}
CODE_SUFFIXES = ('.py', '.sh', '.mjs', '.js', '.ts')
CURATED_BINS = ['bwrap', 'setcap', 'getcap', 'Xvfb', 'Xephyr', 'x11vnc', 'xrandr', 'xdotool', 'openbox', 'pdftoppm',
                'tesseract', 'ffmpeg', 'xclip', 'pactl', 'pw-cli', 'docker', 'git', 'gh']


def run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def load_index(repo):
    """Every captured path (relative to $HOME) from the per-component index."""
    paths = set()
    for f in glob.glob(str(repo / 'manifest/index/*.jsonl.gz')):
        with gzip.open(f, 'rt') as handle:
            for line in handle:
                paths.add(json.loads(line)['p'])
    return paths


class Handled:
    """What the manifest already accounts for without capturing bytes."""

    def __init__(self, repo, planned=False):
        comps = json.loads((repo / 'manifest/components.json').read_text())
        self.declared = {path for comp in comps['components'] for path in comp['paths']} if planned else set()
        self.declared_system = {row['path'] for row in comps.get('system', [])} if planned else set()
        self.state = {s['path'] for s in comps.get('state', []) if not s['path'].startswith('docker-volume:')}
        self.prefixes = set(self.state)
        self.prefixes |= {s['path'] for s in comps.get('secrets', [])} | {a['path'] for a in comps.get('closure_allow', [])}
        self.prefixes |= {o['p'] for o in json.loads((repo / 'manifest/omitted.json').read_text())}
        outside = comps.get('outside', {})
        self.patterns = {kind: [entry['match'] for entry in outside.get(kind, [])] for kind in ('units', 'system', 'docker', 'paths', 'apt')}

    def path(self, rel):
        parts = rel.split('/')
        return (any('/'.join(parts[:i]) in self.prefixes | self.declared for i in range(1, len(parts) + 1))
                or self.outside('paths', rel))

    def outside(self, kind, name):
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.patterns[kind])


def load_system(repo):
    """Captured system files, as absolute paths (the system/ tree mirrors /)."""
    root, out = repo / 'system', set()
    if root.exists():
        for dp, dn, fn in os.walk(root):
            for name in fn + [d for d in dn if os.path.islink(os.path.join(dp, d))]:
                out.add('/' + os.path.relpath(os.path.join(dp, name), root))
    return out


def unit_props(scope):
    """{unit id: {FragmentPath, DropInPaths, ExecStart source}} for units the manager knows about."""
    base = ['systemctl'] + (['--user'] if scope == 'user' else [])
    _, listed, _ = run(base + ['list-unit-files', '--no-legend', '--plain',
                               '--type=service,timer,path,socket,target', '--state=enabled,enabled-runtime,static,linked,linked-runtime'])
    _, loaded, _ = run(base + ['list-units', '--all', '--no-legend', '--plain', '--type=service,timer,path,socket,target'])
    names = sorted({line.split()[0] for text in (listed, loaded) for line in text.splitlines() if line.strip()}
                   - {''})
    names = [n for n in names if '@.' not in n]      # a template has no instance to show
    props = {}

    def show(batch):
        _, out, _ = run(base + ['show', '--property=Id,FragmentPath,DropInPaths,UnitFileState,ActiveState,TriggeredBy'] + batch)
        for block in out.strip().split('\n\n'):
            fields = dict(part.split('=', 1) for part in block.splitlines() if '=' in part)
            if fields.get('Id'):
                props[fields['Id']] = fields

    for i in range(0, len(names), 100):
        show(names[i:i + 100])
    for name in [n for n in names if n not in props]:     # one bad name fails its whole batch: ask again singly
        show([name])

    def live(fields):
        return fields.get('UnitFileState') in ENABLED or fields.get('ActiveState') in ('active', 'activating')

    # part of the running setup: enabled, active, or started by a timer or path unit that is
    return {unit: fields for unit, fields in props.items()
            if live(fields) or any(live(props.get(trigger, {})) for trigger in fields.get('TriggeredBy', '').split())}


def owned_by_package(paths):
    """The subset of paths that dpkg owns."""
    owned = set()
    for i in range(0, len(paths), 400):
        _, out, _ = run(['dpkg', '-S'] + paths[i:i + 400])
        for line in out.splitlines():
            if ': ' in line:
                owned.add(line.split(': ', 1)[1].strip())
    return owned


def check_units(index, system_files, handled):
    gaps = []
    for scope in ('user', 'system'):
        for unit, fields in unit_props(scope).items():
            if handled.outside('units', unit):
                continue
            for path in filter(None, [fields.get('FragmentPath', '')] + fields.get('DropInPaths', '').split()):
                if scope == 'user' and path.startswith(f'{HOME}/'):
                    rel = path[len(str(HOME)) + 1:]
                    if rel not in index and not handled.path(rel):
                        gaps.append(('units', path, f'{scope} unit {unit} is enabled or loaded but its file is not captured'))
                elif scope == 'system' and path.startswith('/etc/') and path not in system_files | handled.declared_system:
                    gaps.append(('units', path, f'system unit {unit} is not captured under system/'))
    return gaps


def check_system(system_files, handled):
    candidates = []
    for top in ('/usr/local/bin', '/usr/local/lib', '/usr/local/sbin', '/usr/local/libexec'):
        for dp, dn, fn in os.walk(top):
            dn[:] = [d for d in dn if d != '__pycache__' and os.path.relpath(os.path.join(dp, d), top).count(os.sep) < 3]
            candidates += [os.path.join(dp, f) for f in fn]
    unowned = [p for p in candidates if p not in owned_by_package(candidates)]
    return [('system', p, '/usr/local file not owned by a package and not captured under system/')
            for p in unowned if p not in system_files | handled.declared_system and not handled.outside('system', p)]


def check_caps(system_files, handled):
    _, out, _ = run(['getcap', '-r', '/usr/local', '/usr/bin', '/usr/sbin'])
    caps = [line.split(' ', 1)[0] for line in out.splitlines() if line.strip()]
    gaps = []
    owned = owned_by_package(caps)
    for path in caps:
        if path not in owned and path not in system_files | handled.declared_system and not handled.outside('system', path):
            gaps.append(('caps', path, 'file capability not owned by a package and not captured; a manual setcap step is needed'))
    return gaps


def check_docker(repo, handled, texts, planned=False):
    """Images the stack uses (a container exists from it, or the config or a unit names it) must be in docker.json.
    An image that a container of the setup (components.json docker.containers) runs is never excused by an "outside"
    pattern (2026-11-13: the memory API's new image was tagged like the memory experiments, engmem-retain-*)."""
    known = {image['id'] for image in json.loads((repo / 'manifest/docker.json').read_text()).get('images', [])}
    spec = json.loads((repo / 'manifest/components.json').read_text()).get('docker', {})
    if planned:
        known |= set(spec.get('images', []))
    setup = {f'container {name}' for name in spec.get('containers', [])}
    _, out, _ = run(['docker', 'image', 'ls', '--no-trunc', '--format', '{{.ID}} {{.Repository}}:{{.Tag}}'])
    refs = {}
    for line in out.splitlines():
        image_id, _, ref = line.partition(' ')
        if image_id and '<none>' not in ref:
            refs.setdefault(image_id, set()).add(ref)
    _, out, _ = run(['docker', 'ps', '-a', '--no-trunc', '--format', '{{.Image}} {{.Names}}'])
    used = {}
    for line in out.splitlines():
        image, _, name = line.partition(' ')
        _, full, _ = run(['docker', 'inspect', '--format', '{{.Image}}', name])
        used.setdefault(full.strip(), set()).add(f'container {name}')
    text = '\n'.join(texts)
    for image_id, names in refs.items():
        for ref in names:
            if ref in text or ref.rsplit(':', 1)[0] + '@sha256:' in text:
                used.setdefault(image_id, set()).add('named in the config or a unit')
    gaps = []
    for image_id, why in sorted(used.items()):
        label = sorted(refs.get(image_id, {image_id[:19]}))[0]
        if image_id in known or (handled.outside('docker', label) and not why & setup):
            continue
        _, digests, _ = run(['docker', 'image', 'inspect', '--format', '{{join .RepoDigests " "}}', image_id])
        if any(digest in text for digest in digests.split()):
            continue                                   # pinned by digest where it is used: a registry pull restores it
        gaps.append(('docker', label, f'in use ({sorted(why)[0]}{", …" if len(why) > 1 else ""}) but not in manifest/docker.json'))
    return gaps


def check_runs(index, handled, state):
    """Code below $HOME that a unit runs and that exists only as state. Data a unit reads from state is the fresh-state
    question (tools/fresh_state.py), not a capture gap."""
    gaps, seen = [], set()
    for scope in ('user', 'system'):
        for unit, fields in unit_props(scope).items():
            if handled.outside('units', unit):
                continue
            for path in filter(None, [fields.get('FragmentPath', '')] + fields.get('DropInPaths', '').split()):
                if not path.startswith((f'{HOME}/', '/etc/')) or not os.path.isfile(path):
                    continue
                text = Path(path).read_text(errors='replace').replace('%h', str(HOME))
                for line in re.findall(r'^(?:Exec\w+|WorkingDirectory)=(.*)$', text, re.M):
                    for ref in re.findall(re.escape(str(HOME)) + r'/[^\s"\':;,]+', line):
                        rel = ref[len(str(HOME)) + 1:].rstrip('/')
                        if (unit, rel) in seen or rel in index or rel in handled.declared or not os.path.exists(ref):
                            continue
                        seen.add((unit, rel))
                        parts = rel.split('/')
                        code = os.path.isfile(ref) and (ref.endswith(CODE_SUFFIXES) or os.access(ref, os.X_OK))
                        if code and any('/'.join(parts[:i]) in state for i in range(1, len(parts) + 1)):
                            gaps.append(('runs', rel, f'{unit} runs this code, and it exists only as state'))
    return gaps


def check_mounts(repo, index, handled):
    wanted = set(json.loads((repo / 'manifest/components.json').read_text()).get('docker', {}).get('containers', []))
    _, out, _ = run(['docker', 'ps', '--format', '{{.Names}}'])
    gaps = []
    for name in sorted(n for n in out.split() if n in wanted or n.startswith('engmem-local')):
        if name not in wanted and not handled.outside('docker', name):
            gaps.append(('mounts', name, 'running container of the setup is not in components.json docker.containers'))
        _, mounts, _ = run(['docker', 'inspect', '--format', '{{range .Mounts}}{{.Source}}\n{{end}}', name])
        for source in filter(None, mounts.splitlines()):
            if source.startswith(f'{HOME}/'):
                rel = source[len(str(HOME)) + 1:]
                if rel not in index and not handled.path(rel):
                    gaps.append(('mounts', rel, f'container {name} mounts this, and it is neither captured nor state'))
    return gaps


def check_launch(index, handled):
    gaps, bin_dir = [], HOME / '.local/bin'
    for entry in sorted(os.scandir(bin_dir), key=lambda e: e.name):
        rel = f'.local/bin/{entry.name}'
        known = rel in index or handled.path(rel)
        if entry.is_symlink():
            target = os.path.realpath(entry.path)
            parts = target[len(str(HOME)) + 1:].split('/')
            captured = target[len(str(HOME)) + 1:] in index or any('/'.join(parts[:i]) in handled.declared
                                                                     for i in range(1, len(parts) + 1))
            if not known and target.startswith(f'{HOME}/') and captured:
                gaps.append(('launch', rel, f'link to a captured file ({target[len(str(HOME)) + 1:]}) is not captured'))
        elif known and entry.is_file() and entry.stat().st_size < 8192:
            try:
                text = Path(entry.path).read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if not text.startswith('#!'):
                continue
            for ref in re.findall(r'(?:\$HOME|\$\{HOME\}|' + re.escape(str(HOME)) + r')/([^\s"\':;,)]+)', text):
                ref = ref.rstrip('/')
                real = os.path.realpath(HOME / ref)        # a launcher may go through a release link such as current/
                real = real[len(str(HOME)) + 1:] if real.startswith(f'{HOME}/') else ref
                if os.path.exists(HOME / ref) and not ({ref, real} & index) and not handled.path(ref) and not handled.path(real):
                    gaps.append(('launch', ref, f'run by the captured launcher {rel} but not captured'))
    return gaps


def check_procs(index, handled):
    """Files under $HOME that this user's running processes execute or were started with."""
    uid, seen, gaps = os.getuid(), {}, []
    for entry in os.scandir('/proc'):
        if not entry.name.isdigit():
            continue
        try:
            if os.stat(entry.path).st_uid != uid:
                continue
            files = [os.readlink(f'{entry.path}/exe')]
            files += [arg for arg in Path(f'{entry.path}/cmdline').read_bytes().decode(errors='replace').split('\0')[1:6]
                      if arg.startswith(f'{HOME}/')]
            name = Path(f'{entry.path}/comm').read_text().strip()
        except OSError:
            continue
        for path in files:
            path = path.removesuffix(' (deleted)')
            if path.startswith(f'{HOME}/') and os.path.isfile(path):
                seen.setdefault(os.path.realpath(path), name)
    for path, name in sorted(seen.items()):
        if not path.startswith(f'{HOME}/'):
            continue
        rel = path[len(str(HOME)) + 1:]
        if rel not in index and not handled.path(rel):
            gaps.append(('procs', rel, f'run by a live process ({name}) but not captured'))
    return gaps


def check_secrets(repo):
    components = json.loads((repo / 'manifest/components.json').read_text())
    listed = {s['path'] for s in components.get('secrets', [])} | {s['path'] for s in components.get('state', [])}
    text = (HOME / '.config/opencode/opencode.jsonc').read_text()
    gaps = []
    for ref in sorted(set(re.findall(r'\{file:([^}\s"]+)\}', text))):
        if ref.startswith('~/'):
            rel = ref[2:]
        elif ref.startswith(f'{HOME}/'):
            rel = ref[len(str(HOME)) + 1:]
        elif ref.startswith('/'):
            rel = ref
        else:
            rel = os.path.normpath(os.path.join('.config/opencode', ref))
        parts = rel.split('/')
        if not any('/'.join(parts[:i]) in listed for i in range(1, len(parts) + 1)):
            gaps.append(('secrets', rel, 'referenced by opencode.jsonc but not listed in components.json secrets or state'))
    return gaps


def check_apt(repo, unit_text, handled):
    listed = set()
    for line in (repo / 'manifest/apt-packages.txt').read_text().splitlines():
        if line.strip() and not line.startswith('#'):
            listed.add(line.split()[0])
    binaries = set(CURATED_BINS)
    for text in unit_text:
        for match in re.finditer(r'^ExecStart=\S*?(/(?:usr/)?s?bin/[^\s]+)', text, re.M):
            binaries.add(os.path.basename(match.group(1)))
    gaps, found = [], {}
    for name in sorted(binaries):
        path = shutil.which(name)
        if not path or not path.startswith(SYSTEM_BIN_DIRS):
            continue
        _, out, _ = run(['dpkg', '-S', path])
        package = out.split(':', 1)[0].strip() if ': ' in out else None
        if package and package.split(':')[0] not in listed | APT_BASE and not handled.outside('apt', package.split(':')[0]):
            found.setdefault(package.split(':')[0], []).append(name)
    for package, names in sorted(found.items()):
        gaps.append(('apt', package, f'provides {", ".join(names)} but is not in manifest/apt-packages.txt'))
    return gaps


def check_linger():
    _, out, _ = run(['loginctl', 'show-user', getpass.getuser(), '-p', 'Linger'])
    return [] if 'Linger=yes' in out else [('linger', getpass.getuser(), 'linger is off; a fresh host would stop the user units at logout')]


def unit_texts():
    texts = []
    for scope in ('user', 'system'):
        for fields in unit_props(scope).values():
            for path in filter(None, [fields.get('FragmentPath', '')] + fields.get('DropInPaths', '').split()):
                if path.startswith((f'{HOME}/', '/etc/')) and os.path.isfile(path):
                    texts.append(Path(path).read_text(errors='replace'))
    return texts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--repo', default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument('--json')
    ap.add_argument('--planned', action='store_true')
    a = ap.parse_args()
    repo = Path(a.repo)
    try:
        index, system_files, handled = load_index(repo), load_system(repo), Handled(repo, a.planned)
        texts = unit_texts() + [(HOME / '.config/opencode/opencode.jsonc').read_text()]
        gaps = []
        for name, check in [('units', lambda: check_units(index, system_files, handled)),
                            ('system', lambda: check_system(system_files, handled)),
                            ('caps', lambda: check_caps(system_files, handled)),
                            ('docker', lambda: check_docker(repo, handled, texts, a.planned)),
                            ('runs', lambda: check_runs(index, handled, handled.state)),
                            ('mounts', lambda: check_mounts(repo, index, handled)),
                            ('launch', lambda: check_launch(index, handled)),
                            ('procs', lambda: check_procs(index, handled)),
                            ('secrets', lambda: check_secrets(repo)), ('apt', lambda: check_apt(repo, texts, handled)),
                            ('linger', check_linger)]:
            found = check()
            gaps += found
            print(f'{name:8} {len(found):4} gap(s)')
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f'cannot run a check: {error}', file=sys.stderr)
        sys.exit(2)
    for kind, item, why in gaps:
        print(f'  [{kind}] {item}\n      {why}')
    if a.json:
        Path(a.json).write_text(json.dumps([{'kind': k, 'item': i, 'why': w} for k, i, w in gaps], indent=1, ensure_ascii=False))
    print(f'total: {len(gaps)} gap(s)')
    sys.exit(1 if gaps else 0)


if __name__ == '__main__':
    main()
