#!/bin/sh
# Run a command of this repository's tests sealed off from the machine: its own /tmp, /run, process space, network, IPC and
# HOME, so that an X server, a browser or a message bus started in there meets nothing of the user's. The private /tmp
# matters: an X server started in another process space with the host's /tmp removed the sockets of the real displays
# (2026-11-23 23:16, :1). Every test that starts an X server is run this way, and nowhere else:
#
#   ./sealed.sh <folder to keep results in> python3 -B -m unittest -v test_feed_host
#   ./sealed.sh <folder to keep results in> python3 -B -m unittest discover -p 'test_*.py'
#
# The command starts in this directory (read only). What it writes to $OUT stays; everything else goes with it.
# On the machine it is for, it is itself run with a memory limit (the work package's ops/capped.sh), whose HOME is a
# throwaway one: the user's own home is looked up, so that it is the user's directories that are hidden here.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=$(mkdir -p "$1" && cd "$1" && pwd); shift
HOST=$(getent passwd "$(id -u)" | cut -d: -f6)
RC=$HOST/.config/opencode-browser-private-display/openbox-rc.xml
set -- env "$@"
[ -f "$RC" ] && BIND_RC="--ro-bind $RC /tmp/home/.config/opencode-browser-private-display/openbox-rc.xml" || BIND_RC=
PW=$HOST/.cache/ms-playwright
[ -d "$PW" ] && BIND_PW="--ro-bind $PW /tmp/home/.cache/ms-playwright" || BIND_PW=
# shellcheck disable=SC2086  # the two binds are words or nothing
exec bwrap --unshare-user --unshare-pid --unshare-net --unshare-ipc --unshare-uts --die-with-parent --new-session \
  --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --tmpfs /run --tmpfs /var/tmp \
  --tmpfs "$HOST/.config" --tmpfs "$HOST/.local/state" --tmpfs "$HOST/.local/share/opencode-screen-journal" \
  --tmpfs "$HOST/.ssh" --tmpfs "$HOST/.claude" --tmpfs "$HOST/.gnupg" \
  --perms 0700 --dir /tmp/home --perms 0700 --dir /tmp/home/.config --perms 0700 --dir /tmp/home/.cache $BIND_RC $BIND_PW \
  --perms 0700 --dir /tmp/run --perms 1777 --dir /tmp/.X11-unix --bind "$OUT" "$OUT" --chdir "$HERE" \
  --clearenv --setenv HOME /tmp/home --setenv PATH /usr/bin:/bin --setenv LANG zh_CN.UTF-8 --setenv TMPDIR /tmp \
  --setenv XDG_RUNTIME_DIR /tmp/run --setenv USER frank --setenv OUT "$OUT" --setenv EVIDENCE_DIR "$OUT" \
  --setenv OPENCODE_SEALED 1 --setenv LIBGL_ALWAYS_SOFTWARE 1 --setenv GALLIUM_DRIVER llvmpipe \
  --setenv __GLX_VENDOR_LIBRARY_NAME mesa --setenv __EGL_VENDOR_LIBRARY_FILENAMES /usr/share/glvnd/egl_vendor.d/50_mesa.json \
  --setenv PYTHONDONTWRITEBYTECODE 1 ${SEALED_ENV:-} \
  "$@"
