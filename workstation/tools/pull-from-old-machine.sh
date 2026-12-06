#!/usr/bin/env bash
# Copy the secrets (and optionally the state) that the snapshot leaves out, from the old machine to this one.
#
#   tools/pull-from-old-machine.sh OLD [--state] [--memory-db] [--dry-run] [--live-ok]
#
#   OLD          ssh host of the old machine (user@host, as in ~/.ssh/config), or a local directory that holds a copy
#                of the old home directory (for example a mounted backup: /media/usb/frank-home)
#   (default)    secrets only: API keys, service passwords, tokens (docs/SECRETS.md)
#   --state      also sessions, memory bank files, Kernel ledger, Trace store, logins of agy and the visible browser
#                (manifest/components.json "state"). Stop OpenCode and the services on the old machine first: SQLite
#                databases copied while they are being written can be inconsistent. The script checks and refuses
#                unless --live-ok is given.
#   --memory-db  also the memory Postgres database (pg_dumpall on the old machine, restored into this machine's
#                engmem-local-pg container); consistent even while the old machine runs
#   --dry-run    show what would be copied
#
# Never deletes anything here; a local file that rsync replaces is kept as <file>.before-pull-<time>.
set -euo pipefail
here="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
[ $# -ge 1 ] || { sed -n '2,20p' "$0"; exit 2; }
old="$1"; shift
want_state=0 memory_db=0 dry=() live_ok=0
for a in "$@"; do
  case "$a" in
    --state) want_state=1 ;;
    --memory-db) memory_db=1 ;;
    --dry-run) dry=(--dry-run) ;;
    --live-ok) live_ok=1 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done
home="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["home"])' "$here/manifest/components.json")"
[ "$HOME" = "$home" ] || { echo "run as the user whose home is $home" >&2; exit 1; }
stamp="$(date +%Y%m%dT%H%M%S)"
list="$(mktemp)"; excl="$(mktemp)"
trap 'rm -f "$list" "$excl"' EXIT

python3 -I - "$here/manifest/components.json" "$here/manifest/omitted.json" "$want_state" "$list" "$excl" <<'PY'
import json, sys
comps = json.load(open(sys.argv[1]))
try:
    omitted = json.load(open(sys.argv[2]))
except FileNotFoundError:
    omitted = []
want_state = sys.argv[3] == '1'
paths, excludes = set(), set()
for s in comps.get('secrets', []):
    paths.add(s['path'])
for o in omitted:
    if o['why'] == 'secret' or want_state:
        paths.add(o['p'])
if want_state:
    for s in comps.get('state', []):
        if s['path'].startswith('docker-volume:'):
            continue
        paths.add(s['path'])
        excludes.update(s.get('except', []))
# drop paths already covered by a listed parent
keep = sorted(p for p in paths if not any(p != q and p.startswith(q + '/') for q in paths))
open(sys.argv[4], 'w').write(''.join(p + '\n' for p in keep))
open(sys.argv[5], 'w').write(''.join('/' + e + '\n' for e in sorted(excludes)))
PY

if [[ "$old" == /* ]]; then
  src="${old%/}/"
  remote=()
else
  src="$old:$home/"
  remote=(ssh -o BatchMode=yes "$old")
fi

if [ "$want_state" = 1 ] && [ "$live_ok" = 0 ] && [ ${#remote[@]} -gt 0 ]; then
  busy="$("${remote[@]}" 'for u in engmem-local.target engmem-local-frank.target cgci-local.service code-intelligence-gateway.service; do systemctl --user is-active --quiet "$u" && echo "$u"; done; systemctl is-active --quiet cwkd-protected.service && echo cwkd-protected.service; pgrep -u "$(id -u)" -x opencode >/dev/null && echo opencode; true')"
  if [ -n "$busy" ]; then
    cat >&2 <<EOF
still running on $old:
$busy
Stop them there first so the databases are copied consistently:
  quit every OpenCode window, then
  systemctl --user stop engmem-local-frank.target engmem-local.target engmem-local-link engmem-local-status \\
    cgci-local code-intelligence-gateway opencode-browser-agent-bsk opencode-media-upload-http agy-native-provider agy-gateway
  sudo systemctl stop cwkd-protected
(or pass --live-ok to copy anyway)
EOF
    exit 1
  fi
fi

echo "copying $(wc -l < "$list") paths from $src"
rsync -aH -r --numeric-ids --info=progress2 --files-from="$list" --exclude-from="$excl" \
  --backup --suffix=".before-pull-$stamp" --ignore-missing-args "${dry[@]}" "$src" "$home/"

if [ "$memory_db" = 1 ]; then
  if [ ${#remote[@]} -eq 0 ]; then
    echo "--memory-db needs an ssh host (it dumps the running database there)" >&2; exit 1
  fi
  dump="$HOME/.cache/opencode-setup/engmem-pg-$stamp.sql"
  mkdir -p "$(dirname "$dump")"
  echo "dumping the memory database on $old -> $dump"
  [ ${#dry[@]} -gt 0 ] && exit 0
  "${remote[@]}" 'docker exec engmem-local-pg pg_dumpall -U engmem --clean --if-exists' > "$dump"
  systemctl --user start engmem-local-pg.service
  for _ in $(seq 60); do docker exec engmem-local-pg pg_isready -U engmem >/dev/null 2>&1 && break; sleep 1; done
  echo "restoring into this machine's engmem-local-pg (errors about the current role or database are expected)"
  docker exec -i engmem-local-pg psql -q -U engmem -d postgres -v ON_ERROR_STOP=0 < "$dump" >/dev/null
  echo "memory database restored; start the rest with: python3 tools/install.py --skip-system --start"
fi
echo done
