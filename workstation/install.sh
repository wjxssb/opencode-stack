#!/usr/bin/env bash
# New machine: put this whole OpenCode setup back.
#
#   git clone https://github.com/wjxssb/opencode-stack.git && cd opencode-stack/workstation && ./install.sh
#
# Steps: checks (Ubuntu 24.04, any user, gh not needed: the repository and its releases are public) -> apt packages -> tools/install.py (download the
# release packs, write every file byte for byte and verify it, system files with sudo, docker images and containers,
# systemd units). Any option after the script name goes to tools/install.py (see `python3 tools/install.py -h`);
# --no-apt skips the apt step.
set -euo pipefail
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$here"

apt=1
args=()
for a in "$@"; do
  case "$a" in
    --no-apt) apt=0 ;;
    *) args+=("$a") ;;
  esac
done

say() { printf '\n== %s\n' "$*"; }
home="$(python3 -I -c 'import json; print(json.load(open("manifest/components.json"))["home"])')"

say "checks"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ] || echo "warning: built on Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}"
[ "$(uname -m)" = x86_64 ] || { echo "the binaries are linux-x64 only" >&2; exit 1; }
# Any user: files that name the snapshot's home path, uid or user are rewritten for this user after they are verified,
# and the manifests that record their hashes are resealed (tools/install.py relocate()).
if [ "$(id -u)" = 0 ]; then echo "run this as the user who will use OpenCode, not root (it asks for sudo when needed)" >&2; exit 1; fi
[ "$HOME" = "$home" ] || echo "note: captured for $home; installing for $HOME (paths are rewritten)"

if [ "$apt" = 1 ]; then
  say "apt packages (sudo)"
  mapfile -t pkgs < <(grep -v -E '^\s*(#|$)' manifest/apt-packages.txt)
  missing=()
  for p in "${pkgs[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p"); done
  if [ ${#missing[@]} -gt 0 ]; then
    echo "installing: ${missing[*]}"
    sudo apt-get update
    sudo apt-get install -y "${missing[@]}"
  else
    echo "all present"
  fi
fi

say "python packages for the system Python (this user only)"
# Ubuntu marks its Python as externally managed; these go to ~/.local only, pinned (manifest/python-user.txt)
python3 -m pip install --user --break-system-packages --disable-pip-version-check -q -r manifest/python-user.txt \
  || echo "warning: pip could not install manifest/python-user.txt (GIMP image checks and PDF authoring need it)"

if ! command -v docker >/dev/null; then
  echo "note: docker is not installed; only the optional github MCP server uses it (sudo apt install docker.io)"
elif ! docker info >/dev/null 2>&1; then
  echo "warning: this user cannot use docker yet: sudo usermod -aG docker $USER, then log out and back in"
fi
command -v google-chrome >/dev/null || echo "note: google-chrome is not installed (the Tier 1 browser agent uses it)"

say "install"
rc=0
python3 -I tools/install.py "${args[@]}" || rc=$?
# 1 = installed with problems listed in the report (e.g. the agent browser is not paired yet): carry on with the
# downloads and keys; 3 / 75 / anything else = stopped, nothing more to do
if [ "$rc" != 0 ] && [ "$rc" != 1 ]; then exit "$rc"; fi

# files too large for a release asset, from their pinned sources (not for a dry run, a verify or a test target)
case " ${args[*]} " in
  *" --dry-run "*|*" --verify "*|*" --rollback "*|*" --target-root "*) ;;
  *)
    say "large files from their pinned sources"
    with=""
    for i in "${!args[@]}"; do [ "${args[$i]}" = --with ] && with="${args[$((i+1))]:-}"; done
    python3 -I tools/fetch_externals.py ${with:+--with "$with"} || echo "warning: a pinned file is missing; run tools/fetch_externals.py again"
    ;;
esac

say "keys and logins"
if [ -t 0 ]; then
  python3 -I tools/keys.py setup || true
else
  python3 -I tools/keys.py || true
  echo "then, in a terminal: python3 tools/keys.py setup"
fi

exit "$rc"
