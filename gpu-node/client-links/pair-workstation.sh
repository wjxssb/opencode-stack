#!/usr/bin/env bash
# Pair a workstation with an OpenCode GPU node. Run ON THE WORKSTATION, as the user who runs OpenCode.
#
#   pair-workstation.sh <ssh-alias> [--no-enable] [--dry-run]
#
# <ssh-alias> must already log in non-interactively (key in ~/.ssh/config; ssh -o BatchMode=yes works).
# What it does, idempotently:
#   1. asks the node for its runtime dir and install manifest (~/.config/opencode-gpu/install.json)
#   2. writes ~/.config/opencode-gpu-link/<alias>.env (REMOTE_RUNTIME_DIR=...)
#   3. copies the client tokens over ssh into 0600 files (never printed):
#        node ~/.local/state/opencode-asr/client.token -> ~/.local/state/opencode-voice/asr.token
#        node ~/.local/state/opencode-rag/client.token -> ~/.local/state/opencode-rag/client.token
#   4. installs opencode-asr-link@.service / opencode-rag-link@.service (+ drop-in) and enables <unit>@<alias>
#   5. prints the two environment variables OpenCode's figures plugin needs
# A different existing file is kept as <name>.bak-<timestamp> before it is replaced.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
alias_=""
enable=1
dry=0
for arg in "$@"; do
  case "$arg" in
    --no-enable) enable=0 ;;
    --dry-run) dry=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; exit 2 ;;
    *) alias_="$arg" ;;
  esac
done
[ -n "$alias_" ] || { echo "usage: $0 <ssh-alias> [--no-enable] [--dry-run]" >&2; exit 2; }
case "$alias_" in *[!A-Za-z0-9._-]*) echo "the ssh alias may only hold letters, digits, '.', '_' and '-'" >&2; exit 2 ;; esac

stamp="$(date +%Y%m%d-%H%M%S)"
say() { printf '%s\n' "$*"; }
do_() { if [ "$dry" = 1 ]; then say "[dry-run] $*"; else "$@"; fi; }
ssh_() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$alias_" "$@"; }

# install_file SRC DEST MODE: copy when different, keeping the old file as a backup
install_file() {
  local src="$1" dest="$2" mode="$3"
  if [ -e "$dest" ] && cmp -s "$src" "$dest"; then chmod "$mode" "$dest"; return 0; fi
  if [ -e "$dest" ]; then do_ mv "$dest" "$dest.bak-$stamp"; say "    kept the old $dest as $dest.bak-$stamp"; fi
  do_ install -D -m "$mode" "$src" "$dest"
  say "    wrote $dest"
}

say "==> asking $alias_ about its install"
ssh_ true || { echo "ssh $alias_ does not log in non-interactively; fix ~/.ssh/config first" >&2; exit 1; }
# expanded by the node's shell, not here
# shellcheck disable=SC2016
remote_runtime="$(ssh_ 'printf %s "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"')"
manifest="$(ssh_ 'cat .config/opencode-gpu/install.json 2>/dev/null' || true)"
[ -n "$manifest" ] || say "    no install manifest on the node (install.sh not run yet?); continuing with the defaults"
runner="$(printf '%s' "$manifest" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("figures_runner",""))
except Exception: print("")')"
say "    remote runtime dir: $remote_runtime"

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
umask 077

say "==> link settings"
printf 'REMOTE_RUNTIME_DIR=%s\n' "$remote_runtime" > "$tmp/link.env"
install_file "$tmp/link.env" "$HOME/.config/opencode-gpu-link/$alias_.env" 0644

say "==> tokens (copied over ssh, never shown)"
copy_token() {
  local remote="$1" local_="$2"
  if ! ssh_ "test -r $remote"; then say "    $remote not on the node yet (that service is not installed); skipped"; return 0; fi
  ssh_ "cat $remote" > "$tmp/token"
  [ "$(wc -c < "$tmp/token")" -ge 32 ] || { echo "token $remote on the node is too short" >&2; exit 1; }
  mkdir -p "$(dirname "$local_")"; chmod 700 "$(dirname "$local_")"
  install_file "$tmp/token" "$local_" 0600
}
# remote paths are relative to the node user's home directory (where ssh starts)
copy_token .local/state/opencode-asr/client.token "$HOME/.local/state/opencode-voice/asr.token"
copy_token .local/state/opencode-rag/client.token "$HOME/.local/state/opencode-rag/client.token"

say "==> link units"
units="$HOME/.config/systemd/user"
install_file "$here/opencode-asr-link@.service" "$units/opencode-asr-link@.service" 0644
install_file "$here/opencode-rag-link@.service" "$units/opencode-rag-link@.service" 0644
install_file "$here/opencode-rag-link@.service.d/preserve-dir.conf" "$units/opencode-rag-link@.service.d/preserve-dir.conf" 0644
do_ systemctl --user daemon-reload
if [ "$enable" = 1 ]; then
  for u in opencode-asr-link opencode-rag-link; do
    if systemctl --user is-enabled --quiet "$u.service" 2>/dev/null; then
      say "    disabling the old single-host $u.service (the template replaces it)"
      do_ systemctl --user disable --now "$u.service"
    fi
    do_ systemctl --user enable --now "$u@$alias_.service"
  done
fi

say "==> check"
if [ "$dry" = 0 ] && [ "$enable" = 1 ]; then
  sleep 3
  for s in "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/opencode-asr/asr.sock" "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/opencode-rag/rag.sock"; do
    if [ -S "$s" ]; then say "    ok: $s"; else say "    not yet: $s (journalctl --user -u 'opencode-*-link@$alias_' -n 20)"; fi
  done
fi
cat <<EOF

Figures (FLUX pictures) do not use a link: OpenCode's figures worker runs the node's figgen.py over ssh.
Set these for OpenCode (for example in the environment of opencode.service):
    OPENCODE_FIGURES_HOST=$alias_
    OPENCODE_FIGURES_RUNNER=${runner:-<prefix on the node>/comfyui/opencode-figures/current/figgen.py}
EOF
